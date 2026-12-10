"""Runtime registry and evaluators for Strategy Spec Risk/EE payloads."""

from __future__ import annotations

from ati_shared_sdk.common.pretrade_risk import bind_pretrade_risk_rule

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, EEStateMetrics, ee_signal_context_from_action, evaluate_ee
from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule, no_overnight_positions_state
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec, RiskManagementSpec
from ati_shared_sdk.common.risk.engine import RiskDecision
from ati_shared_sdk.common.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel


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

    @property
    def deployment_key(self) -> tuple[str, ...]:
        return (*self.key, str(self.metadata.get("deploymentId") or self.metadata.get("deployment_id") or ""))


class SpecRiskRuntimeRegistry:
    """In-memory Strategy Spec runtime registry owned by the Risk service."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, ...], SpecRuntimeRecord] = {}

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
                and key != record.deployment_key
            ]
            for key in stale_keys:
                self._records.pop(key, None)
        self._records[record.deployment_key] = record

    def unregister(
        self,
        *,
        workflow_id: str,
        strategy_id: str,
        spec_hash: str,
    ) -> SpecRuntimeRecord | None:
        matches = [key for key, record in self._records.items()
                   if record.key == (workflow_id, strategy_id, spec_hash)]
        return self._records.pop(matches[0]) if len(matches) == 1 else None

    def resolve(
        self,
        *,
        workflow_id: str | None,
        strategy_id: str | None,
        spec_hash: str | None,
        deployment_id: Any = None,
    ) -> SpecRuntimeRecord | None:
        if not workflow_id or not strategy_id or not spec_hash:
            return None
        matches = [record for record in self._records.values()
                   if record.key == (workflow_id, strategy_id, spec_hash)
                   and (deployment_id is None or str(record.metadata.get("deploymentId")
                        or record.metadata.get("deployment_id")) == str(deployment_id))]
        return matches[0] if len(matches) == 1 else None

    def unregister_deployment(self, *, deployment_id: str, workflow_id: str, strategy_id: str) -> int:
        """Remove the registered identity without rebuilding a stopped strategy."""
        keys = [key for key, record in self._records.items()
            if record.workflow_id == workflow_id and record.strategy_id == strategy_id
            and _normalize_token(record.metadata.get('deploymentId') or record.metadata.get('deployment_id')) == deployment_id]
        for key in keys:
            self._records.pop(key)
        return len(keys)

    def records(self) -> tuple[SpecRuntimeRecord, ...]:
        return tuple(self._records.values())

    def records_for_symbol(self, symbol: str) -> tuple[SpecRuntimeRecord, ...]:
        normalized = _normalize_token(symbol).upper()
        if not normalized:
            return tuple()
        return tuple(
            record
            for record in self._records.values()
            if (_record_has_strategy_ee(record) or no_overnight_rules(record))
            and normalized in _record_symbols(record)
        )

    def replace_for_symbol(
        self,
        symbol: str,
        records: Sequence[SpecRuntimeRecord],
    ) -> None:
        """Atomically replace the local runtime view for one target symbol."""

        normalized = _normalize_token(symbol).upper()
        if not normalized:
            return
        self._records = {
            key: record
            for key, record in self._records.items()
            if normalized not in _record_symbols(record)
        }
        for record in records:
            self.register(record)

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
        deployments = {value.split(":", 1)[1] for value in identity_set if value.startswith("spec-deployment:")}
        if deployments:
            if len(deployments) != 1:
                return None
            matches = [record for record in self.records_for_symbol(normalized_symbol)
                       if str(record.metadata.get("deploymentId") or record.metadata.get("deployment_id")) in deployments]
            return matches[0] if len(matches) == 1 else None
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
        return matches[0] if len(matches) == 1 else None


def _normalize_token(value: Any) -> str:
    return str(value or "").strip()


def _normalize_position_opened_at(value: str | datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        token = str(value).strip()
        if not token:
            return None
        try:
            parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
        except ValueError:
            return token
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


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


def _record_symbols(record: SpecRuntimeRecord) -> frozenset[str]:
    metadata = record.metadata if isinstance(record.metadata, Mapping) else {}
    raw_symbols = metadata.get("symbols")
    if isinstance(raw_symbols, str):
        raw_symbols = [raw_symbols]
    if isinstance(raw_symbols, Sequence):
        symbols = frozenset(
            _normalize_token(value).upper() for value in raw_symbols if _normalize_token(value)
        )
        if symbols:
            return symbols
    symbol = _normalize_token(
        metadata.get("symbolOverride") or metadata.get("symbol_override") or metadata.get("symbol")
    )
    return frozenset({symbol.upper()}) if symbol else frozenset()


def _record_has_strategy_ee(record: SpecRuntimeRecord) -> bool:
    ee_spec = record.exit_engine_spec
    if ee_spec is None or not ee_spec.enabled:
        return False
    return ee_spec.strategy_ee_spec is not None


def no_overnight_rules(record: SpecRuntimeRecord) -> tuple[Mapping[str, Any], ...]:
    """Only explicitly enabled Strategy Risk policies opt into session handling."""
    spec = record.risk_management_spec
    if spec is None or not spec.enabled:
        return ()
    return tuple(
        rule for rule in spec.rules.get("position", [])
        if isinstance(rule, Mapping) and rule.get("enabled") is not False
        and str(rule.get("type") or rule.get("ruleType") or "") == "no_overnight_positions"
    )


def no_overnight_state(
    record: SpecRuntimeRecord, *, symbol: str, timestamp: str | datetime,
    position_entry: str | datetime | None = None,
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """Consume the selected calendar from the authoritative runtime registration.

    Never infer a calendar from a ticker or trust entry-order metadata as the
    source of trading hours.  Missing/expired evidence is deliberately unsafe.
    """
    metadata = record.metadata
    windows = metadata.get("sessionWindows")
    results = [
        (rule, no_overnight_positions_state(
            timestamp, rule.get("params") or {}, session_windows=windows,
            position_entry=position_entry, symbol=symbol,
        )) for rule in no_overnight_rules(record)
    ]
    return next((item for item in results if item[1].get("forceCloseDue")),
                next((item for item in results if item[1].get("entryBlocked")),
                     results[0] if results else None))


def no_overnight_exit_decision(
    record: SpecRuntimeRecord, *, symbol: str, quantity: float,
    timestamp: str | datetime, position_entry: str | datetime | None,
) -> dict[str, Any] | None:
    state = no_overnight_state(record, symbol=symbol, timestamp=timestamp,
                               position_entry=position_entry)
    if state is None or abs(quantity) <= 1e-9:
        return None
    rule, result = state
    if result.get("reasonCode") == "POSITION_TIMESTAMP_INVALID":
        # A new fill can arrive before the risk observation clock reaches its
        # broker timestamp. Its entry session is not yet proven; let the next
        # observation evaluate it rather than selling on a clock conflict.
        return None
    if position_entry is None:
        result = {**result, "forceCloseDue": True,
                  "reason": "position entry timestamp is required for session risk",
                  "metrics": {**dict(result.get("metrics") or {}), "reasonCode": "POSITION_SESSION_MISSING"}}
    if not result.get("forceCloseDue"):
        return None
    return {
        "permitted": False, "reason": result.get("reason"),
        "action": {"type": "EXIT_POSITION", "quantity": abs(quantity),
                   "reason": result.get("reason")},
        "source": {"ruleId": rule.get("ruleId") or "no_overnight_positions",
                   "ruleType": "no_overnight_positions", "layer": "risk"},
        "metrics": dict(result.get("metrics") or {}),
        "workflowId": record.workflow_id, "strategyId": record.strategy_id,
        "specHash": record.spec_hash,
    }


class SpecEEStateStore:
    """In-memory EE state store scoped to a local Risk service runtime."""

    def __init__(self) -> None:
        self._states: dict[tuple[str, ...], EEContext] = {}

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
        position_opened_at: str | datetime | None = None,
    ) -> bool:
        entry_time = _normalize_position_opened_at(position_opened_at)
        return (
            existing.position.side == side
            and abs(existing.position.quantity - abs(float(quantity))) <= 1e-9
            and abs(existing.position.entry_price - float(avg_cost)) <= 1e-9
            and (
                entry_time is None
                or _normalize_position_opened_at(existing.position.entry_time) == entry_time
            )
        )

    @staticmethod
    def _same_lifecycle(
        existing: EEContext,
        *,
        quantity: float,
        side: str,
        position_opened_at: str | datetime | None = None,
    ) -> bool:
        """Return whether an Account snapshot belongs to the same net position.

        Same-side fills change quantity and average cost without starting a
        new position lifecycle.  A known opening timestamp remains the
        lifecycle boundary so a later same-side position cannot inherit state
        after the account was flat.
        """

        if existing.position.side != side:
            return False
        entry_time = _normalize_position_opened_at(position_opened_at)
        if entry_time is not None:
            return _normalize_position_opened_at(existing.position.entry_time) == entry_time
        # Without an opening timestamp, a size change is the only positive
        # evidence of an add/reduce event in the same net position.  A pure
        # cost change at unchanged size may be a close/reopen and resets state.
        return abs(existing.position.quantity - abs(float(quantity))) > 1e-9

    @staticmethod
    def _rebase_context(
        existing: EEContext,
        *,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str,
        position_opened_at: str | datetime | None = None,
    ) -> EEContext:
        """Update Account cost without restarting the position's EE lifecycle."""

        entry_time = (
            _normalize_position_opened_at(position_opened_at)
            or _normalize_position_opened_at(existing.position.entry_time)
        )
        # Initial R/ATR, executable SL/TP, activated stages and completed
        # partial exits belong to the lifecycle, not to a particular Account
        # snapshot. Rebuilding them would allow an add-on to loosen a profit
        # stop and seed a different R from the latest ATR.
        context = existing.model_copy(deep=True)
        context.position.symbol = symbol
        context.position.quantity = abs(float(quantity))
        context.position.entry_time = entry_time
        if abs(float(avg_cost) - existing.position.entry_price) <= 1e-9:
            return context
        context.position.entry_price = float(avg_cost)
        # Performance remains measured from Account's current average cost.
        # Keep the activated stage even if rebased MFE/RR falls below its
        # activation threshold; protection must not move backwards.
        high = existing.state_metrics.high_watermark
        low = existing.state_metrics.low_watermark
        if side == "long":
            context.state_metrics.mfe_points = (
                max(float(high) - float(avg_cost), 0.0) if high is not None else 0.0
            )
            context.state_metrics.mae_points = (
                max(float(avg_cost) - float(low), 0.0) if low is not None else 0.0
            )
        else:
            context.state_metrics.mfe_points = (
                max(float(avg_cost) - float(low), 0.0) if low is not None else 0.0
            )
            context.state_metrics.mae_points = (
                max(float(high) - float(avg_cost), 0.0) if high is not None else 0.0
            )
        if context.position.current_price is not None:
            direction = 1.0 if side == "long" else -1.0
            context.risk.unrealized_pnl_points = direction * (
                context.position.current_price - float(avg_cost)
            )
            if context.risk.initial_risk_points:
                context.risk.current_rr = (
                    context.risk.unrealized_pnl_points / context.risk.initial_risk_points
                )
        return context

    @staticmethod
    def _build_context(
        *,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str,
        position_opened_at: str | datetime | None = None,
    ) -> EEContext:
        return EEContext(
            position=EEPosition(
                symbol=symbol,
                side=side,
                quantity=abs(float(quantity)),
                entryPrice=float(avg_cost),
                entryTime=_normalize_position_opened_at(position_opened_at),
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
        position_lifecycle_id: str | None = None,
    ) -> tuple[str, ...]:
        return (
            *record.deployment_key,
            self._position_identity_key(
                symbol=symbol,
                local_symbol=local_symbol,
                contract_id=contract_id,
            ),
            position_lifecycle_id or "",
        )

    def get_or_create(
        self,
        *,
        record: SpecRuntimeRecord,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str | None,
        position_opened_at: str | datetime | None = None,
        local_symbol: str | None = None,
        contract_id: int | None = None,
        position_lifecycle_id: str | None = None,
    ) -> EEContext:
        key = self._state_key(
            record=record,
            symbol=symbol,
            local_symbol=local_symbol,
            contract_id=contract_id,
            position_lifecycle_id=position_lifecycle_id,
        )
        position_side = self._position_side(quantity, side)
        existing = self._states.get(key)
        if existing is not None and self._same_position(
            existing,
            quantity=quantity,
            avg_cost=avg_cost,
            side=position_side,
            position_opened_at=position_opened_at,
        ):
            return existing
        if existing is not None and self._same_lifecycle(
            existing,
            quantity=quantity,
            side=position_side,
            position_opened_at=position_opened_at,
        ):
            context = self._rebase_context(
                existing,
                symbol=symbol,
                quantity=quantity,
                avg_cost=avg_cost,
                side=position_side,
                position_opened_at=position_opened_at,
            )
            self._states[key] = context
            return context
        context = self._build_context(
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=position_side,
            position_opened_at=position_opened_at,
        )
        self._states[key] = context
        return context

    def restore(
        self,
        *,
        record: SpecRuntimeRecord,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str | None,
        snapshot: Mapping[str, Any],
        position_opened_at: str | datetime | None = None,
        local_symbol: str | None = None,
        contract_id: int | None = None,
        position_lifecycle_id: str | None = None,
    ) -> bool:
        """Restore a durable EE context only when it is the same position."""

        try:
            context = EEContext.model_validate(snapshot)
        except Exception:
            return False
        position_side = self._position_side(quantity, side)
        same_position = self._same_position(
            context,
            quantity=quantity,
            avg_cost=avg_cost,
            side=position_side,
            position_opened_at=position_opened_at,
        )
        if not same_position and not self._same_lifecycle(
            context,
            quantity=quantity,
            side=position_side,
            position_opened_at=position_opened_at,
        ):
            return False
        key = self._state_key(
            record=record,
            symbol=symbol,
            local_symbol=local_symbol,
            contract_id=contract_id,
            position_lifecycle_id=position_lifecycle_id,
        )
        if not same_position:
            context = self._rebase_context(
                context,
                symbol=symbol,
                quantity=quantity,
                avg_cost=avg_cost,
                side=position_side,
                position_opened_at=position_opened_at,
            )
        self._states[key] = context
        return True

    def clear_for_symbol(self, symbol: str) -> None:
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            return
        self._states = {
            key: context
            for key, context in self._states.items()
            if str(context.position.symbol or "").strip().upper() != normalized
        }

    def replace(
        self,
        *,
        record: SpecRuntimeRecord,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str | None,
        position_opened_at: str | datetime | None = None,
        local_symbol: str | None = None,
        contract_id: int | None = None,
        position_lifecycle_id: str | None = None,
    ) -> EEContext:
        position_side = self._position_side(quantity, side)
        context = self._build_context(
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=position_side,
            position_opened_at=position_opened_at,
        )
        self._states[
            self._state_key(
                record=record,
                symbol=symbol,
                local_symbol=local_symbol,
                contract_id=contract_id,
                position_lifecycle_id=position_lifecycle_id,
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
    risk_distance: float | None = None,
    reference_levels: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    atr: float | None = None,
    account_equity: float | None = None,
    positions_by_symbol: Mapping[str, float] | None = None,
    legacy_events: Sequence[RiskEvent] = (),
    timestamp: str | datetime | None = None,
    last_realized_loss_at: str | datetime | None = None,
    no_overnight_timestamp: str | datetime | None = None,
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
    session_state = no_overnight_state(
        record, symbol=symbol, timestamp=no_overnight_timestamp or timestamp or datetime.now(timezone.utc)
    )
    if session_state is not None and session_state[1].get("entryBlocked"):
        rule, state = session_state
        return _blocked(
            rule_id=str(rule.get("ruleId") or "no_overnight_positions"),
            symbol=symbol, message=str(state.get("reason") or "session entry blocked"),
            decision_trace_id=decision_trace_id,
            metrics={**_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)), **dict(state.get("metrics") or {})},
        )
    reverse_block = _block_opposite_position_entry(
        record=record,
        symbol=symbol,
        side=side,
        quantity=quantity,
        decision_trace_id=decision_trace_id,
        positions_by_symbol=positions_by_symbol or {},
        shadowed_asset_rules=len(legacy_events),
    )
    if reverse_block is not None:
        return reverse_block
    events: list[RiskEvent] = []
    unsupported: list[str] = []
    signal = _order_runtime_signal(
        symbol=symbol,
        side=side,
        quantity=quantity,
        entry_price=entry_price,
        stop_price=stop_price,
        risk_distance=risk_distance,
        reference_levels=reference_levels,
        metadata=metadata,
        atr=atr,
        timestamp=timestamp,
    )
    runtime_context: dict[str, Any] = {
        "sessionWindows": record.metadata.get("sessionWindows"),
        "hasOpenPosition": False,
    }
    point_value = _default_point_value(symbol)
    if point_value is not None:
        runtime_context["instrument"] = {"pointValue": point_value}
    if account_equity is not None:
        runtime_context["account"] = {"equity": float(account_equity)}
    runtime_context["clock"] = {"timestamp": signal["timestamp"]}
    runtime_context["lifecycle"] = {"lastRealizedLossAt": last_realized_loss_at}
    for scope in ("preEntry", "order", "position"):
        for rule in spec.rules.get(scope, []):
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            rule_type = str(rule.get("type") or rule.get("ruleType") or "").strip()
            rule_id = str(rule.get("ruleId") or rule.get("rule_id") or "").strip()
            if rule_type in {"max_position_age", "max_unrealized_loss", "no_overnight_positions"}:
                continue
            runtime_rule = bind_pretrade_risk_rule(
                rule, scope=scope, exit_engine_spec=record.exit_engine_spec,
            )
            result = evaluate_runtime_risk_rule(
                runtime_rule,
                scope=scope,
                signal=signal,
                default_quantity=quantity,
                positions_by_symbol=positions_by_symbol or {},
                point_value_resolver=_default_point_value,
                runtime_context=runtime_context,
            )
            if result is None:
                if rule_type:
                    unsupported.append(rule_id)
                continue
            decision = str(result.get("decision") or "").strip().lower()
            if decision not in {"block", "degrade"}:
                continue
            metrics = {
                **_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
                **(dict(result.get("metrics") or {}) if isinstance(result.get("metrics"), Mapping) else {}),
                "side": side.value,
            }
            events.append(
                _event(
                    rule_id=rule_id,
                    symbol=symbol,
                    message=str(result.get("reason") or f"{rule_id} {decision}"),
                    level=RiskEventLevel.CRITICAL if decision == "block" else RiskEventLevel.WARNING,
                    decision_trace_id=decision_trace_id,
                    metrics=metrics,
                )
            )
    if unsupported:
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
    return RiskDecision(permitted=True)


def evaluate_position_risk_v2(
    *,
    record: SpecRuntimeRecord,
    symbol: str,
    quantity: float,
    avg_cost: float,
    market_price: float,
    holding_seconds: int | None,
    position_opened_at: str | datetime | None,
    timestamp: str | datetime | None = None,
    include_session_risk: bool = True,
) -> dict[str, Any] | None:
    """Evaluate continuous Strategy Risk rules against an actual open position."""

    spec = record.risk_management_spec
    if spec is None or not spec.enabled:
        return None
    session_exit = no_overnight_exit_decision(
        record, symbol=symbol, quantity=quantity,
        timestamp=timestamp or datetime.now(timezone.utc), position_entry=position_opened_at,
    ) if include_session_risk else None
    if session_exit is not None:
        return session_exit
    point_value = _default_point_value(symbol) or 1.0
    signed_quantity = float(quantity)
    unrealized_pnl = (float(market_price) - float(avg_cost)) * signed_quantity * point_value
    current_time = timestamp or datetime.now(timezone.utc)
    signal = {
        "timestamp": current_time,
        "symbol": symbol,
        "positionOpenedAt": position_opened_at,
        "positionAgeSeconds": holding_seconds,
        "unrealizedPnl": unrealized_pnl,
    }
    for rule in spec.rules.get("position", []):
        if not isinstance(rule, Mapping) or rule.get("enabled") is False:
            continue
        rule_type = str(rule.get("type") or rule.get("ruleType") or "").strip()
        if rule_type not in {"max_position_age", "max_unrealized_loss"}:
            continue
        result = evaluate_runtime_risk_rule(rule, scope="position", signal=signal)
        if not isinstance(result, Mapping) or str(result.get("decision") or "").lower() != "block":
            continue
        return {
            "permitted": False,
            "reason": result.get("reason"),
            "action": {
                "type": "EXIT_POSITION",
                "quantity": abs(float(quantity)),
                "reason": result.get("reason"),
            },
            "source": {
                "ruleId": result.get("ruleId"),
                "ruleType": rule_type,
                "layer": "risk",
            },
            "metrics": dict(result.get("metrics") or {}),
            "workflowId": record.workflow_id,
            "strategyId": record.strategy_id,
            "specHash": record.spec_hash,
        }
    return None


def _block_opposite_position_entry(
    *,
    record: SpecRuntimeRecord,
    symbol: str,
    side: OrderSide,
    quantity: float,
    decision_trace_id: str | None,
    positions_by_symbol: Mapping[str, float],
    shadowed_asset_rules: int,
) -> RiskDecision | None:
    current_position = _position_for_symbol(symbol, positions_by_symbol)
    if current_position is None or abs(current_position) <= 1e-9:
        return None
    if not (
        (side is OrderSide.SELL and current_position > 0)
        or (side is OrderSide.BUY and current_position < 0)
    ):
        return None
    position_side = "long" if current_position > 0 else "short"
    message = (
        "strategy entry signal is opposite to the current "
        f"{position_side} position and is blocked by Strategy EE reverse-signal policy"
    )
    return _blocked(
        rule_id="risk.spec.reverse_signal_entry_blocked",
        symbol=symbol,
        message=message,
        decision_trace_id=decision_trace_id,
        metrics={
            **_runtime_metrics(record, shadowed_asset_rules=shadowed_asset_rules),
            "currentSymbolPosition": current_position,
            "currentPositionSide": position_side,
            "requestedSide": side.value,
            "requestedQuantity": abs(float(quantity)),
        },
    )


def _position_for_symbol(symbol: str, positions_by_symbol: Mapping[str, float]) -> float | None:
    normalized = _normalize_token(symbol).upper()
    if not normalized:
        return None
    for key, value in positions_by_symbol.items():
        if _normalize_token(key).upper() != normalized:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def evaluate_exit_v2(
    *,
    record: SpecRuntimeRecord,
    symbol: str,
    quantity: float,
    avg_cost: float,
    market_price: float,
    market_high: float | None = None,
    market_open: float | None = None,
    market_volume: float | None = None,
    market_average_volume: float | None = None,
    market_timestamp: str | datetime | None = None,
    market_low: float | None = None,
    atr: float | None = None,
    side: str | None = None,
    decision_trace_id: str | None = None,
    state_store: SpecEEStateStore | None = None,
    holding_bars: int | None = None,
    holding_seconds: int | None = None,
    position_opened_at: str | datetime | None = None,
    signal_action: str | None = None,
    signal_side: str | None = None,
    signal_route_key: str | None = None,
    signal_route_episode_id: str | None = None,
    owner_route_key: str | None = None,
    entry_route_episode_id: str | None = None,
    market_timeframe: str | None = None,
    is_bar_close: bool = False,
    confirmed_timeframes: Sequence[str] = (),
    local_symbol: str | None = None,
    contract_id: int | None = None,
    position_lifecycle_id: str | None = None,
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
    context = (
        state_store.get_or_create(
            record=record,
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=side,
            position_opened_at=position_opened_at,
            local_symbol=local_symbol,
            contract_id=contract_id,
            position_lifecycle_id=position_lifecycle_id,
        )
        if state_store is not None
        else EEContext(
            position=EEPosition(
                symbol=symbol,
                side="long" if str(side or ("long" if quantity >= 0 else "short")).lower() != "short" else "short",
                quantity=abs(float(quantity)),
                entryPrice=float(avg_cost),
                entryTime=_normalize_position_opened_at(position_opened_at),
            )
        )
    )
    if context.state == "NEW" and holding_bars == 0 and holding_seconds is None:
        context.state_metrics = EEStateMetrics()
    known_entry = _normalize_position_opened_at(position_opened_at)
    if (
        state_store is not None
        and holding_seconds is not None
        and context.state_metrics.holding_seconds > max(0, int(holding_seconds))
        # Event clocks can arrive out of order. An unchanged authoritative
        # entry identity proves this is still the same protected lifecycle.
        and not (known_entry is not None
                 and known_entry == _normalize_position_opened_at(context.position.entry_time))
    ):
        context = state_store.replace(
            record=record,
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=side,
            position_opened_at=position_opened_at,
            local_symbol=local_symbol,
            contract_id=contract_id,
        )
    if holding_bars is not None:
        context.state_metrics.holding_bars = max(0, int(holding_bars))
        if holding_bars == 0 and holding_seconds is None:
            context.state_metrics.holding_seconds = 0
    if holding_seconds is not None:
        context.state_metrics.holding_seconds = max(0, int(holding_seconds))
    if owner_route_key is not None:
        context.position.owner_route_key = owner_route_key
    if entry_route_episode_id is not None:
        context.position.entry_route_episode_id = entry_route_episode_id
    snapshot_signal_action, snapshot_signal_side = ee_signal_context_from_action(signal_action, signal_side)
    decision = evaluate_ee(
        ee_spec,
        context,
        EEMarketSnapshot(
            price=float(market_price),
            open=market_open,
            volume=market_volume,
            averageVolume=market_average_volume,
            timestamp=market_timestamp.isoformat() if isinstance(market_timestamp, datetime) else market_timestamp,
            high=market_high,
            low=market_low,
            timeframe=market_timeframe,
            atr=atr,
            isBarClose=is_bar_close,
            confirmedTimeframes=list(confirmed_timeframes),
            signalAction=snapshot_signal_action,
            signalSide=snapshot_signal_side,
            signalRouteKey=signal_route_key,
            signalRouteEpisodeId=signal_route_episode_id,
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


def _order_runtime_signal(
    *,
    symbol: str,
    side: OrderSide,
    quantity: float,
    entry_price: float | None,
    stop_price: float | None,
    risk_distance: float | None,
    reference_levels: Mapping[str, Any] | None,
    metadata: Mapping[str, Any] | None,
    atr: float | None,
    timestamp: str | datetime | None,
) -> dict[str, Any]:
    signal: dict[str, Any] = {
        "symbol": symbol,
        "side": side.value,
        "quantity": abs(float(quantity)),
        "riskAdjustedQuantity": abs(float(quantity)),
        "targetQuantity": abs(float(quantity)),
        "timestamp": timestamp or datetime.now(timezone.utc),
    }
    if entry_price is not None:
        signal["entryPrice"] = float(entry_price)
        signal["price"] = float(entry_price)
    if stop_price is not None:
        signal["stopPrice"] = float(stop_price)
        if entry_price is not None:
            if side is OrderSide.BUY:
                signal["riskDistance"] = float(entry_price) - float(stop_price)
            else:
                signal["riskDistance"] = float(stop_price) - float(entry_price)
    if risk_distance is not None:
        signal["riskDistance"] = float(risk_distance)
    if reference_levels:
        signal["referenceLevels"] = dict(reference_levels)
    if metadata:
        signal["metadata"] = dict(metadata)
    if atr is not None:
        signal["atr"] = float(atr)
    return signal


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


def _risk_stop_atr_multiple(record: SpecRuntimeRecord) -> float | None:
    ee_spec = record.exit_engine_spec
    strategy_ee = ee_spec.strategy_ee_spec if ee_spec is not None else None
    if strategy_ee is None:
        return None
    for rule in strategy_ee.layers.risk:
        if not rule.enabled:
            continue
        params = dict(rule.params or {})
        if resolve_ee_rule_semantic(rule.type, params) == "hard_stop.atr_multiple":
            return _float_param(params, "value")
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
