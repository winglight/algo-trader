"""Paper-only U1 parity projection from persisted Strategy Spec evidence."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Mapping, Sequence

from pydantic import ValidationError

from ati_shared_sdk.common.basket_oms import (
    BasketPortfolioStateV1,
    project_basket_parity_state,
    project_basket_runtime_parity_layers,
)
from ati_shared_sdk.common.runtime_parity import (
    EvidenceLevel,
    ParityLayer,
    RuntimeParityShadowInputV1,
    build_runtime_parity_artifact,
    canonicalize_runtime_decimal_value,
    canonicalize_runtime_feature_trace,
    canonicalize_runtime_fill_trace,
    canonicalize_runtime_order_trace,
    canonicalize_runtime_parity_value,
    canonicalize_runtime_risk_decision_trace,
    canonicalize_runtime_signal_trace,
    compute_runtime_portfolio_risk_input_hash,
    project_runtime_portfolio_risk_shadow,
    project_runtime_fill_cost_attribution,
)
from ati_shared_sdk.common.schemas import OrderIntentV2, project_runtime_exit_order_intent
from ati_shared_sdk.common.schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    parse_utc_datetime,
)
from ati_shared_sdk.common.single_asset_oms import (
    SingleAssetOmsEventV1,
    SingleAssetPortfolioStateV1,
    project_single_asset_oms_pnl_parity,
    project_single_asset_oms_parity_state,
    replay_single_asset_oms_lifecycle,
    create_single_asset_portfolio_state,
)


def _semantic_event_projection(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for event in events:
        projected.append(
            {
                key: canonicalize_runtime_parity_value(event[key])
                for key in (
                    "event_name",
                    "eventName",
                    "trace_type",
                    "traceType",
                    "trace_id",
                    "traceId",
                    "node_id",
                    "nodeId",
                    "correlation_id",
                    "correlationId",
                    "severity",
                    "payload",
                    "occurred_at",
                    "occurredAt",
                )
                if event.get(key) is not None
            }
        )
    return sorted(projected, key=lambda item: repr(item))


def _canonical_paper_feature_trace(
    runtime_events: Sequence[Mapping[str, Any]],
    *,
    expected_nodes: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    observations = [
        event["payload"]["featureTrace"]
        for event in runtime_events
        if isinstance(event.get("payload"), Mapping)
        and isinstance(event["payload"].get("featureTrace"), Mapping)
    ]
    trace = canonicalize_runtime_feature_trace(observations)
    actual_nodes = {(row["nodeId"], row["nodeType"]) for row in trace}
    if actual_nodes != expected_nodes:
        raise UnifiedRuntimeContractError(
            "paper feature trace must cover every expected feature node exactly"
        )
    return trace


def _canonical_paper_cycle_traces(
    runtime_events: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    cycles = [
        (index, event)
        for index, event in enumerate(runtime_events)
        if str(event.get("event_name") or event.get("eventName") or "").strip()
        == "runtime.parity.cycle_completed"
    ]
    if not cycles:
        return None
    ordered = sorted(
        cycles,
        key=lambda item: (
            int(item[1].get("id") or 0),
            str(item[1].get("occurred_at") or item[1].get("occurredAt") or ""),
            item[0],
        ),
    )
    signals: list[Mapping[str, Any]] = []
    risk_decisions: list[Mapping[str, Any]] = []
    for _index, event in ordered:
        payload = event.get("payload")
        if (
            not isinstance(payload, Mapping)
            or payload.get("schemaVersion") != "paper-runtime-parity-cycle.v1"
            or not isinstance(payload.get("signalTrace"), list)
            or not isinstance(payload.get("riskDecisionTrace"), list)
        ):
            raise UnifiedRuntimeContractError(
                "paper runtime parity cycle evidence is incomplete"
            )
        if any(not isinstance(row, Mapping) for row in payload["signalTrace"]):
            raise UnifiedRuntimeContractError(
                "paper runtime parity signal cycle contains an invalid row"
            )
        if any(not isinstance(row, Mapping) for row in payload["riskDecisionTrace"]):
            raise UnifiedRuntimeContractError(
                "paper runtime parity risk cycle contains an invalid row"
            )
        signals.extend(payload["signalTrace"])
        risk_decisions.extend(payload["riskDecisionTrace"])
    return (
        canonicalize_runtime_signal_trace(signals),
        canonicalize_runtime_risk_decision_trace(risk_decisions),
    )


def _capability_values(
    capabilities: Mapping[str, Any],
    snake_key: str,
    camel_key: str,
) -> list[str]:
    raw = capabilities.get(snake_key, capabilities.get(camel_key))
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        raise UnifiedRuntimeContractError(
            f"paper broker capabilities require {snake_key}"
        )
    return sorted({str(value).strip().upper() for value in raw if str(value).strip()})


def paper_runtime_profile_configs(
    *,
    adapter_id: str,
    adapter_environment: str,
    adapter_capabilities: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Project only profile semantics owned by the authoritative Paper path."""

    normalized_adapter = str(adapter_id or "").strip()
    environment = str(adapter_environment or "").strip().upper()
    if not normalized_adapter or environment != "PAPER":
        raise UnifiedRuntimeContractError(
            "paper runtime profile projection requires an explicit PAPER adapter"
        )
    partial_fill_key = (
        "supports_partial_fills"
        if "supports_partial_fills" in adapter_capabilities
        else "supportsPartialFills"
    )
    if partial_fill_key not in adapter_capabilities or not isinstance(
        adapter_capabilities.get(partial_fill_key), bool
    ):
        raise UnifiedRuntimeContractError(
            "paper broker capabilities require supports_partial_fills bool"
        )
    return {
        "fee": {
            "commissionSource": "order_fills.commission",
            "currencySource": "order_fills.commission_currency",
        },
        "cost": {
            "marketImpactEvidence": "missing",
            "slippageEvidence": "missing",
        },
        "fill": {
            "fillIdentitySource": "order_fills.adapter_execution_id",
            "fillSource": "order_fills",
            "fillTimeSource": "order_fills.fill_time",
            "priceSource": "order_fills.price",
            "quantitySource": "order_fills.quantity",
        },
        "execution": {
            "adapterId": normalized_adapter,
            "assetClasses": _capability_values(
                adapter_capabilities, "asset_classes", "assetClasses"
            ),
            "environment": environment,
            "orderTypes": _capability_values(
                adapter_capabilities, "order_types", "orderTypes"
            ),
            "supportsPartialFills": adapter_capabilities[partial_fill_key],
            "timeInForce": _capability_values(
                adapter_capabilities, "time_in_force", "timeInForce"
            ),
        },
    }


def _validate_paper_runtime_profiles(
    parsed: RuntimeParityShadowInputV1,
    *,
    adapter_id: str,
    adapter_environment: str,
    adapter_capabilities: Mapping[str, Any] | None,
) -> None:
    if not parsed.profile_snapshots:
        return
    if adapter_capabilities is None:
        raise UnifiedRuntimeContractError(
            "paper profileSnapshots require broker capability evidence"
        )
    actual = paper_runtime_profile_configs(
        adapter_id=adapter_id,
        adapter_environment=adapter_environment,
        adapter_capabilities=adapter_capabilities,
    )
    for snapshot in parsed.profile_snapshots:
        if snapshot.config != actual[snapshot.kind]:
            raise UnifiedRuntimeContractError(
                f"paper {snapshot.kind} profile config does not match authoritative runtime evidence"
            )


def _semantic_order_projection(orders: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for order in orders:
        projected.append(
            {
                key: canonicalize_runtime_parity_value(order[key])
                for key in (
                    "symbol",
                    "adapterId",
                    "side",
                    "status",
                    "quantity",
                    "filledQuantity",
                    "avgFillPrice",
                    "realizedPnl",
                    "unrealizedPnl",
                    "commission",
                    "intentType",
                    "positionEffect",
                    "intentId",
                    "signalNodeId",
                    "eeRuleId",
                    "correlationId",
                    "executedAt",
                    "metadata",
                )
                if order.get(key) is not None
            }
        )
    return sorted(projected, key=lambda item: repr(item))


def _attributed_paper_order_trace(
    orders: Sequence[Mapping[str, Any]],
    order_intents: Sequence[OrderIntentV2],
) -> list[dict[str, Any]]:
    intents = {
        (intent.command_id, intent.client_order_id): intent
        for intent in order_intents
    }
    attributed: list[dict[str, Any]] = []
    for order in orders:
        identity = (
            str(order.get("commandId") or "").strip(),
            str(order.get("clientOrderId") or "").strip(),
        )
        intent = intents.get(identity)
        if intent is None:
            raise UnifiedRuntimeContractError(
                "paper order trace contains a row outside explicit OrderIntentV2"
            )
        attributed.append(
            {
                **dict(order),
                "intentId": intent.intent_id,
                "commandId": intent.command_id,
                "clientOrderId": intent.client_order_id,
                "strategyIntentId": intent.strategy_intent_id,
                "instrumentId": intent.instrument_id,
                "side": intent.side,
                "quantityDecimal": intent.quantity_decimal,
                "reduceOnly": intent.reduce_only,
            }
        )
    if len(attributed) != len(order_intents):
        raise UnifiedRuntimeContractError(
            "paper order trace does not cover every explicit OrderIntentV2"
        )
    return canonicalize_runtime_order_trace(attributed)


def _paper_order_with_logical_identity(order: Mapping[str, Any]) -> dict[str, Any]:
    projected = dict(order)
    identity = order.get("runtimeV2Identity")
    if not isinstance(identity, Mapping):
        return projected
    required = {
        key: str(identity.get(key) or "").strip()
        for key in ("intentId", "commandId", "clientOrderId", "strategyIntentId")
    }
    if any(not value for value in required.values()):
        raise UnifiedRuntimeContractError(
            "paper runtimeV2Identity requires complete logical identity"
        )
    projected.update(required)
    return projected


def _expand_paper_runtime_exit_intents(
    parsed: RuntimeParityShadowInputV1,
    orders: Sequence[Mapping[str, Any]],
) -> tuple[RuntimeParityShadowInputV1, list[dict[str, Any]]]:
    rewritten = [_paper_order_with_logical_identity(order) for order in orders]
    intents_by_identity = {
        (intent.command_id, intent.client_order_id): intent
        for intent in parsed.order_intents
    }
    orders_by_id = {
        int(order["orderId"]): order
        for order in rewritten
        if order.get("orderId") is not None and int(order["orderId"]) > 0
    }
    generated: list[OrderIntentV2] = []
    for index, order in enumerate(rewritten):
        identity = (
            str(order.get("commandId") or "").strip(),
            str(order.get("clientOrderId") or "").strip(),
        )
        if identity in intents_by_identity:
            continue
        trigger_type = str(order.get("runtimeExitTriggerType") or "").strip()
        trigger_id = str(order.get("runtimeExitTriggerId") or "").strip()
        entry_links = order.get("entryOrderLinks")
        has_exit_evidence = bool(trigger_type or trigger_id or entry_links)
        if not has_exit_evidence:
            continue
        if (
            not trigger_type
            or not trigger_id
            or not isinstance(entry_links, Sequence)
            or isinstance(entry_links, (str, bytes, bytearray))
            or len(entry_links) != 1
            or not isinstance(entry_links[0], Mapping)
        ):
            raise UnifiedRuntimeContractError(
                "paper system exit requires one explicit entry order link and runtime trigger"
            )
        raw_entry_order_id = entry_links[0].get(
            "order_id", entry_links[0].get("orderId")
        )
        try:
            entry_order_id = int(raw_entry_order_id)
        except (TypeError, ValueError) as exc:
            raise UnifiedRuntimeContractError(
                "paper system exit entry order link is invalid"
            ) from exc
        entry_order = orders_by_id.get(entry_order_id)
        if entry_order is None:
            raise UnifiedRuntimeContractError(
                "paper system exit entry order link is outside deployment scope"
            )
        entry_identity = (
            str(entry_order.get("commandId") or "").strip(),
            str(entry_order.get("clientOrderId") or "").strip(),
        )
        entry_intent = intents_by_identity.get(entry_identity)
        if entry_intent is None or entry_intent.reduce_only:
            raise UnifiedRuntimeContractError(
                "paper system exit entry order link lacks explicit OrderIntentV2 attribution"
            )
        quantity = order.get("quantity", order.get("filledQuantity"))
        linked_quantity = entry_links[0].get("quantity")
        if quantity is None or linked_quantity is None:
            raise UnifiedRuntimeContractError(
                "paper system exit requires order and attributed entry quantities"
            )
        if Decimal(str(quantity)) != Decimal(str(linked_quantity)):
            raise UnifiedRuntimeContractError(
                "paper system exit quantity does not match its entry order attribution"
            )
        event_time = order.get("orderTimestamp") or order.get("executedAt")
        if event_time is None:
            raise UnifiedRuntimeContractError(
                "paper system exit requires an authoritative order event time"
            )
        exit_intent = project_runtime_exit_order_intent(
            entry_intent,
            quantity=quantity,
            trigger_type=trigger_type,
            trigger_id=trigger_id,
            event_time=event_time,
        )
        generated.append(exit_intent)
        intents_by_identity[(exit_intent.command_id, exit_intent.client_order_id)] = exit_intent
        rewritten[index] = {
            **order,
            "intentId": exit_intent.intent_id,
            "commandId": exit_intent.command_id,
            "clientOrderId": exit_intent.client_order_id,
            "strategyIntentId": exit_intent.strategy_intent_id,
        }
    if not generated:
        return parsed, rewritten
    payload = parsed.model_dump(mode="json", by_alias=True, exclude_none=True)
    payload["orderIntents"] = [
        intent.model_dump(mode="json", by_alias=True, exclude_none=True)
        for intent in (*parsed.order_intents, *generated)
    ]
    return RuntimeParityShadowInputV1.model_validate(payload), rewritten


def _semantic_fill_trace(fills: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for fill in fills:
        projected.append(
            {
                key: canonicalize_runtime_parity_value(fill[key])
                for key in (
                    "orderId",
                    "adapterId",
                    "fillId",
                    "timestamp",
                    "quantity",
                    "price",
                    "commission",
                    "realizedPnl",
                    "currency",
                    "commissionCurrency",
                    "pnlCurrency",
                    "sourceHash",
                    "priceMultiplier",
                )
                if fill.get(key) is not None
            }
        )
    return sorted(projected, key=lambda item: repr(item))


def _position_projection(position_groups: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for position in position_groups:
        projected.append(
            {
                key: canonicalize_runtime_parity_value(position[key])
                for key in (
                    "group_key",
                    "groupKey",
                    "symbol",
                    "status",
                    "net_quantity",
                    "netQuantity",
                    "realized_pnl",
                    "realizedPnl",
                    "unrealized_pnl",
                    "unrealizedPnl",
                    "opened_at",
                    "openedAt",
                    "closed_at",
                    "closedAt",
                )
                if position.get(key) is not None
            }
        )
    return sorted(projected, key=lambda item: repr(item))


def _reconcile_paper_position_snapshot(
    *,
    oms_projection: Mapping[str, Any],
    position_groups: Sequence[Mapping[str, Any]],
    allowed_symbols: set[str],
) -> None:
    """Fail closed when the persisted Paper snapshot drifts from OMS fills."""

    if not position_groups:
        return
    net_quantity = Decimal("0")
    for index, group in enumerate(position_groups):
        symbol = str(group.get("symbol") or "").strip().upper()
        if not symbol or symbol not in allowed_symbols:
            raise UnifiedRuntimeContractError(
                "paper position snapshot contains an instrument outside the effective plan"
            )
        raw_quantity = (
            group.get("net_quantity")
            if group.get("net_quantity") is not None
            else group.get("netQuantity")
        )
        if raw_quantity is None:
            raise UnifiedRuntimeContractError(
                f"paper position snapshot row {index} is missing net quantity"
            )
        try:
            net_quantity += Decimal(str(raw_quantity))
        except Exception as exc:
            raise UnifiedRuntimeContractError(
                f"paper position snapshot row {index} has invalid net quantity"
            ) from exc
    oms_quantity = Decimal(str(oms_projection.get("quantityDecimal") or "0"))
    if net_quantity != oms_quantity:
        raise UnifiedRuntimeContractError(
            "paper position snapshot net quantity does not reconcile with Shared OMS replay"
        )


def _reconcile_paper_realized_pnl_snapshot(
    *,
    oms_pnl_projection: Mapping[str, Any],
    position_groups: Sequence[Mapping[str, Any]],
) -> None:
    """Reconcile realized PnL only when the persisted snapshot exposes it."""

    raw_values = [
        (
            group.get("realized_pnl")
            if group.get("realized_pnl") is not None
            else group.get("realizedPnl")
        )
        for group in position_groups
    ]
    if not any(value is not None for value in raw_values):
        return
    if any(value is None for value in raw_values):
        raise UnifiedRuntimeContractError(
            "paper position snapshots expose incomplete realized PnL evidence"
        )
    try:
        snapshot_realized = sum((Decimal(str(value)) for value in raw_values), Decimal("0"))
    except Exception as exc:
        raise UnifiedRuntimeContractError(
            "paper position snapshot contains invalid realized PnL"
        ) from exc
    oms_realized = Decimal(
        str(oms_pnl_projection.get("grossRealizedPnlDecimal") or "0")
    )
    if snapshot_realized != oms_realized:
        raise UnifiedRuntimeContractError(
            "paper position snapshot realized PnL does not reconcile with Shared OMS replay"
        )


def project_paper_single_asset_oms_parity(
    *,
    initial_state: SingleAssetPortfolioStateV1,
    order_intents: Sequence[OrderIntentV2 | Mapping[str, Any]],
    orders: Sequence[Mapping[str, Any]],
    fills: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Replay explicitly attributed Paper ledger rows in the Shared OMS."""

    intents = [OrderIntentV2.model_validate(intent) for intent in order_intents]
    intent_by_identity = {
        (intent.command_id, intent.client_order_id): intent for intent in intents
    }
    if len(intent_by_identity) != len(intents):
        raise UnifiedRuntimeContractError(
            "paper OMS shadow requires unique commandId/clientOrderId pairs"
        )
    if len(orders) != len(intents):
        raise UnifiedRuntimeContractError(
            "paper OMS shadow requires one attributed order row per OrderIntentV2"
        )

    events: list[SingleAssetOmsEventV1] = []
    order_identity_by_id: dict[int, tuple[str, str]] = {}
    seen_orders: set[tuple[str, str]] = set()
    for row in orders:
        command_id = str(row.get("commandId") or "").strip()
        client_order_id = str(row.get("clientOrderId") or "").strip()
        identity = (command_id, client_order_id)
        intent = intent_by_identity.get(identity)
        order_id = int(row.get("orderId") or 0)
        if intent is None or identity in seen_orders or order_id <= 0:
            raise UnifiedRuntimeContractError(
                "paper order row has missing, duplicate, or unknown command identity"
            )
        seen_orders.add(identity)
        order_identity_by_id[order_id] = identity
        status = str(row.get("status") or "").strip().lower().replace(" ", "_")
        if status.startswith("reject"):
            event_type = "ORDER_REJECTED"
        elif status in {"cancelled", "canceled"}:
            event_type = "ORDER_CANCELLED"
        elif status in {
            "submitted",
            "accepted",
            "partiallyfilled",
            "partially_filled",
            "filled",
        }:
            event_type = "ORDER_ACCEPTED"
        else:
            raise UnifiedRuntimeContractError(
                f"unsupported paper OMS order status: {status or '<missing>'}"
            )
        if event_type == "ORDER_ACCEPTED":
            event_time = row.get("orderTimestamp") or row.get("executedAt")
        else:
            event_time = row.get("executedAt") or row.get("orderTimestamp")
        timestamp = row.get("availableAt") or event_time
        events.append(
            SingleAssetOmsEventV1(
                schemaVersion="single-asset-oms-event.v1",
                eventId=str(row.get("eventId") or row.get("adapterOrderId") or "").strip(),
                eventType=event_type,
                commandId=command_id,
                clientOrderId=client_order_id,
                instrumentId=intent.instrument_id,
                executionTargetId=intent.execution_target_id,
                reason=row.get("rejectionReason"),
                eventTime=row.get("eventTime") or event_time or timestamp,
                availableAt=timestamp,
            )
        )

    for row in fills:
        order_id = int(row.get("orderId") or 0)
        identity = order_identity_by_id.get(order_id)
        intent = intent_by_identity.get(identity) if identity is not None else None
        if intent is None:
            raise UnifiedRuntimeContractError(
                "paper fill row references an unknown attributed order"
            )
        fill_id = str(row.get("fillId") or "").strip()
        timestamp = row.get("availableAt") or row.get("timestamp")
        events.append(
            SingleAssetOmsEventV1(
                schemaVersion="single-asset-oms-event.v1",
                eventId=str(row.get("eventId") or fill_id).strip(),
                eventType="FILL",
                commandId=intent.command_id,
                clientOrderId=intent.client_order_id,
                instrumentId=intent.instrument_id,
                executionTargetId=intent.execution_target_id,
                fillId=fill_id,
                fillQuantityDecimal=canonicalize_runtime_decimal_value(row.get("quantity")),
                fillPriceDecimal=canonicalize_runtime_decimal_value(row.get("price")),
                feeDecimal=canonicalize_runtime_decimal_value(
                    row.get("fee", row.get("commission", 0))
                ),
                priceMultiplierDecimal=canonicalize_runtime_decimal_value(
                    row.get("priceMultiplier", 1)
                ),
                eventTime=row.get("eventTime") or row.get("timestamp") or timestamp,
                availableAt=timestamp,
            )
        )
    final_state = replay_single_asset_oms_lifecycle(
        initial_state,
        intents=intents,
        events=events,
    )
    return project_single_asset_oms_parity_state(final_state)


def _positive_number(value: Any) -> bool:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(parsed) and parsed > 0.0


def _failed(exc: Exception, *, adapter_id: str | None) -> dict[str, Any]:
    if isinstance(exc, ValidationError):
        message = "Paper shadow input failed strict contract validation."
    elif isinstance(exc, UnifiedRuntimeContractError):
        message = str(exc)
    else:
        message = "Paper runtime parity capture failed unexpectedly."
    return {
        "schemaVersion": "unified-runtime-shadow-result.v1",
        "authorityMode": "shadow",
        "runnerEnvironment": "paper",
        "adapterId": adapter_id,
        "status": "failed",
        "error": {
            "code": "PAPER_RUNTIME_PARITY_CAPTURE_FAILED",
            "type": type(exc).__name__,
            "message": message,
        },
    }


def capture_paper_runtime_parity_shadow(
    *,
    deployment_id: int,
    run_id: str,
    adapter_id: str,
    adapter_environment: str,
    adapter_capabilities: Mapping[str, Any] | None = None,
    shadow_input: Mapping[str, Any],
    runtime_events: Sequence[Mapping[str, Any]],
    signal_events: Sequence[Mapping[str, Any]],
    risk_events: Sequence[Mapping[str, Any]],
    orders: Sequence[Mapping[str, Any]],
    fills: Sequence[Mapping[str, Any]],
    position_groups: Sequence[Mapping[str, Any]],
    captured_at: Any,
) -> dict[str, Any]:
    """Build an audit artifact without dispatching or modifying any order."""

    try:
        if str(adapter_environment or "").strip().upper() != "PAPER":
            raise UnifiedRuntimeContractError(
                "paper parity capture requires an explicitly reported PAPER adapter environment"
            )
        parsed = RuntimeParityShadowInputV1.model_validate(shadow_input)
        manifest = parsed.run_manifest
        plan = parsed.effective_runtime_plan
        if manifest.environment != "paper":
            raise UnifiedRuntimeContractError("RunManifest environment must be paper")
        if manifest.run_id != run_id:
            raise UnifiedRuntimeContractError("RunManifest runId does not match deployment runId")
        expected_deployment_id = f"spec-deployment:{deployment_id}"
        if plan.deployment_id != expected_deployment_id:
            raise UnifiedRuntimeContractError(
                f"EffectiveRuntimePlan deploymentId must be {expected_deployment_id}"
            )
        if adapter_id not in {item.adapter_id for item in plan.instrument_bindings}:
            raise UnifiedRuntimeContractError(
                "active paper adapter is absent from EffectiveRuntimePlan bindings"
            )
        _validate_paper_runtime_profiles(
            parsed,
            adapter_id=adapter_id,
            adapter_environment=adapter_environment,
            adapter_capabilities=adapter_capabilities,
        )
        missing_order_adapters = [
            index for index, order in enumerate(orders) if not str(order.get("adapterId") or "").strip()
        ]
        if missing_order_adapters:
            raise UnifiedRuntimeContractError(
                "paper order evidence is missing adapterId and cannot be bound to the effective plan"
            )
        mismatched_order_adapters = sorted(
            {
                str(order.get("adapterId") or "").strip()
                for order in orders
                if str(order.get("adapterId") or "").strip() != adapter_id
            }
        )
        if mismatched_order_adapters:
            raise UnifiedRuntimeContractError(
                "paper order evidence contains adapter IDs outside the effective plan binding"
            )
        scoped_order_ids = {
            int(order["orderId"])
            for order in orders
            if order.get("orderId") is not None
        }
        missing_fill_identity = [
            index
            for index, fill in enumerate(fills)
            if not str(fill.get("fillId") or "").strip()
            or not str(fill.get("adapterId") or "").strip()
            or fill.get("orderId") is None
        ]
        if missing_fill_identity:
            raise UnifiedRuntimeContractError(
                "paper fill evidence is missing orderId, adapterId, or fillId"
            )
        if any(int(fill["orderId"]) not in scoped_order_ids for fill in fills):
            raise UnifiedRuntimeContractError(
                "paper fill evidence references an order outside the deployment scope"
            )
        if any(str(fill["adapterId"]).strip() != adapter_id for fill in fills):
            raise UnifiedRuntimeContractError(
                "paper fill evidence contains adapter IDs outside the effective plan binding"
            )
        fill_ids = [str(fill["fillId"]).strip() for fill in fills]
        if len(fill_ids) != len(set(fill_ids)):
            raise UnifiedRuntimeContractError(
                "paper fill evidence contains duplicate adapter execution identity"
            )
        attributed_orders = [dict(order) for order in orders]
        if parsed.order_intents and parsed.basket_strategy_intent is None:
            parsed, attributed_orders = _expand_paper_runtime_exit_intents(
                parsed,
                attributed_orders,
            )

        feature_events = [
            event
            for event in runtime_events
            if isinstance(event.get("payload"), Mapping)
            and str(event["payload"].get("nodeType") or "").startswith("feature.")
        ]
        features_payload = _semantic_event_projection(feature_events) if feature_events else None
        features_level: EvidenceLevel = (
            "triggered_only" if features_payload is not None else "missing"
        )
        if parsed.expected_feature_nodes:
            expected_feature_nodes = {
                (node.node_id, node.node_type)
                for node in parsed.expected_feature_nodes
            }
            features_payload = _canonical_paper_feature_trace(
                runtime_events,
                expected_nodes=expected_feature_nodes,
            )
            features_level = "native_trace"
        signals_payload = _semantic_event_projection(signal_events) if signal_events else None
        signals_level: EvidenceLevel = (
            "triggered_only" if signals_payload is not None else "missing"
        )
        risk_payload = (
            canonicalize_runtime_risk_decision_trace(risk_events)
            if risk_events
            else None
        )
        risk_level: EvidenceLevel = (
            "triggered_only" if risk_payload is not None else "missing"
        )
        cycle_traces = _canonical_paper_cycle_traces(runtime_events)
        if cycle_traces is not None:
            signals_payload, risk_payload = cycle_traces
            signals_level = "native_trace"
            risk_level = "native_trace"
        portfolio_risk_payload = project_runtime_portfolio_risk_shadow(parsed)
        if portfolio_risk_payload is not None:
            risk_payload = portfolio_risk_payload
            risk_level = "exact"
        order_payload = (
            _semantic_order_projection(attributed_orders)
            if attributed_orders
            else None
        )
        orders_level: EvidenceLevel = (
            "projection" if order_payload is not None else "missing"
        )
        filled_orders = [
            order
            for order in attributed_orders
            if str(order.get("status") or "").strip().lower() == "filled"
            or _positive_number(order.get("filledQuantity"))
        ]
        fills_payload = _semantic_fill_trace(fills) if fills else None
        positions_payload = _position_projection(position_groups) if position_groups else None
        positions_level: EvidenceLevel = (
            "aggregate_only" if positions_payload is not None else "missing"
        )
        pnl_payload = (
            {
                "orders": _semantic_order_projection(filled_orders),
                "positionGroups": positions_payload,
            }
            if filled_orders or positions_payload
            else None
        )
        pnl_level: EvidenceLevel = (
            "aggregate_only" if pnl_payload is not None else "missing"
        )
        if parsed.order_intents and parsed.basket_strategy_intent is None:
            intent_instruments = {intent.instrument_id for intent in parsed.order_intents}
            intent_targets = {intent.execution_target_id for intent in parsed.order_intents}
            position_group_ids = {intent.position_group_id for intent in parsed.order_intents}
            if (
                len(intent_instruments) != 1
                or len(intent_targets) != 1
                or len(position_group_ids) != 1
            ):
                raise UnifiedRuntimeContractError(
                    "paper OMS shadow currently requires one instrument, target, and position group"
                )
            first_intent = min(
                parsed.order_intents,
                key=lambda intent: parse_utc_datetime(intent.available_at),
            )
            intents_by_order_identity = {
                (intent.command_id, intent.client_order_id): intent
                for intent in parsed.order_intents
            }
            orders_by_id = {
                int(order["orderId"]): order
                for order in attributed_orders
                if order.get("orderId") is not None
            }
            attributed_fills: list[dict[str, Any]] = []
            for fill in fills:
                order = orders_by_id.get(int(fill["orderId"]))
                identity = (
                    str((order or {}).get("commandId") or "").strip(),
                    str((order or {}).get("clientOrderId") or "").strip(),
                )
                intent = intents_by_order_identity.get(identity)
                if order is None or intent is None:
                    raise UnifiedRuntimeContractError(
                        "paper fill trace lacks explicit OrderIntentV2 attribution"
                    )
                attributed_fills.append(
                    {
                        **fill,
                        "intentId": intent.intent_id,
                        "commandId": intent.command_id,
                        "clientOrderId": intent.client_order_id,
                        "strategyIntentId": intent.strategy_intent_id,
                        "instrumentId": intent.instrument_id,
                        "side": intent.side,
                        "reduceOnly": intent.reduce_only,
                    }
                )
            fills_payload = canonicalize_runtime_fill_trace(attributed_fills)
            initial_state = create_single_asset_portfolio_state(
                state_id=f"{run_id}:paper-oms-shadow",
                run_id=run_id,
                deployment_id=plan.deployment_id,
                position_group_id=first_intent.position_group_id,
                instrument_id=first_intent.instrument_id,
                execution_target_id=first_intent.execution_target_id,
                event_time=first_intent.event_time,
                available_at=first_intent.event_time,
            )
            oms_projection = project_paper_single_asset_oms_parity(
                initial_state=initial_state,
                order_intents=parsed.order_intents,
                orders=attributed_orders,
                fills=fills,
            )
            allowed_symbols = {
                str(order.get("symbol") or "").strip().upper()
                for order in attributed_orders
                if str(order.get("symbol") or "").strip()
            }
            if not allowed_symbols:
                raise UnifiedRuntimeContractError(
                    "paper attributed orders are missing symbols for position reconciliation"
                )
            _reconcile_paper_position_snapshot(
                oms_projection=oms_projection,
                position_groups=position_groups,
                allowed_symbols=allowed_symbols,
            )
            oms_pnl_projection = project_single_asset_oms_pnl_parity(
                oms_projection,
                mark_observation=parsed.mark_observation,
                allowed_dataset_snapshot_ids=(
                    manifest.dataset_snapshot_ids
                    if parsed.mark_observation is not None
                    else None
                ),
            )
            if parsed.fill_cost_observations:
                oms_pnl_projection["executionCostAttribution"] = (
                    project_runtime_fill_cost_attribution(
                        parsed.fill_cost_observations,
                        fills=fills_payload,
                    )
                )
            _reconcile_paper_realized_pnl_snapshot(
                oms_pnl_projection=oms_pnl_projection,
                position_groups=position_groups,
            )
            positions_payload = [oms_projection]
            positions_level = "native_trace"
            pnl_payload = oms_pnl_projection
            pnl_level = "native_trace"
            order_payload = _attributed_paper_order_trace(
                attributed_orders,
                parsed.order_intents,
            )
            orders_level = "native_trace"

        if parsed.basket_strategy_intent is not None:
            basket_layers = project_basket_runtime_parity_layers(
                state_id=f"{run_id}:basket-shadow",
                run_id=run_id,
                strategy_intent=parsed.basket_strategy_intent,
                order_intents=parsed.order_intents,
                events=parsed.basket_oms_events,
            )
            persisted_basket_states = [
                BasketPortfolioStateV1.model_validate(state_payload)
                for group in position_groups
                if isinstance(group.get("metadata"), Mapping)
                and isinstance(
                    state_payload := group["metadata"].get("basketPortfolioState"),
                    Mapping,
                )
            ]
            if len(persisted_basket_states) != 1:
                raise UnifiedRuntimeContractError(
                    "Paper basket parity requires exactly one persisted canonical position-group state"
                )
            if project_basket_parity_state(persisted_basket_states[0]) != basket_layers[
                "positions"
            ][0]:
                raise UnifiedRuntimeContractError(
                    "persisted Paper basket position-group state drifted from OMS replay"
                )
            order_payload = basket_layers["orders"]
            fills_payload = basket_layers["fills"]
            positions_payload = basket_layers["positions"]
            pnl_payload = basket_layers["pnl"]
            orders_level = "native_trace"
            positions_level = "native_trace"
            pnl_level = "native_trace"

        layer_payloads: dict[ParityLayer, Any | None] = {
            "features": features_payload,
            "signals": signals_payload,
            "riskDecisions": risk_payload,
            "orders": order_payload,
            "fills": fills_payload,
            "positions": positions_payload,
            "pnl": pnl_payload,
        }
        evidence_levels: dict[ParityLayer, EvidenceLevel] = {
            "features": features_level,
            "signals": signals_level,
            "riskDecisions": risk_level,
            "orders": orders_level,
            "fills": "native_trace" if fills_payload is not None else "missing",
            "positions": positions_level,
            "pnl": pnl_level,
        }
        artifact = build_runtime_parity_artifact(
            artifact_id=f"{run_id}:runtime-parity:paper",
            run_manifest=manifest,
            effective_plan=plan,
            runner_environment="paper",
            layer_payloads=layer_payloads,
            evidence_levels=evidence_levels,
            captured_at=captured_at,
            multi_asset_data_plan=parsed.multi_asset_data_plan,
            portfolio_risk_input_hash=compute_runtime_portfolio_risk_input_hash(parsed),
            notes={
                "features": (
                    "Complete canonical outputs for every explicitly expected Paper feature node."
                    if features_level == "native_trace"
                    else "Only persisted feature node-completion summaries are available."
                ),
                "signals": (
                    "Complete canonical signal outputs sealed per authoritative Workflow cycle."
                    if signals_level == "native_trace"
                    else "Persisted signal events are limited to runtime-triggered observations."
                ),
                "riskDecisions": (
                    "Exact Shared U3 Portfolio Risk shadow evaluation from the supplied snapshot, projection, policy, subject, and model inputs."
                    if risk_level == "exact"
                    else "Complete canonical entry-risk decisions sealed per authoritative Workflow cycle."
                    if risk_level == "native_trace"
                    else "Persisted risk events may mix native checks and legacy projections."
                ),
                "orders": (
                    "Canonical lifecycle trace for every explicit OrderIntentV2."
                    if orders_level == "native_trace"
                    else "Semantic projection of the authoritative local order ledger."
                ),
                "fills": "Authoritative order_fills rows scoped through deployment orders.",
                "positions": (
                    "Shared OMS replay from explicitly attributed OrderIntentV2, orders, and fills; net quantity reconciled against available deployment position snapshots."
                    if positions_level == "native_trace"
                    else "Latest position-group snapshots, not a complete position event log."
                ),
                "pnl": (
                    "Shared OMS PnL with snapshot-bound MTM and explicit fill-cost attribution; persisted realized PnL reconciled when present."
                    if pnl_level == "native_trace"
                    and parsed.mark_observation is not None
                    and parsed.fill_cost_observations
                    else "Shared OMS realized, fee, and snapshot-bound mark-to-market PnL; persisted realized PnL reconciled when present."
                    if pnl_level == "native_trace"
                    and parsed.mark_observation is not None
                    else "Shared OMS realized PnL with explicit fill-cost attribution; persisted realized PnL reconciled when present."
                    if pnl_level == "native_trace"
                    and parsed.fill_cost_observations
                    else "Shared OMS gross realized PnL, authoritative fill fees, and net realized PnL; persisted realized PnL reconciled when present."
                    if pnl_level == "native_trace"
                    else "Aggregate realized/unrealized values from orders and position-group snapshots."
                ),
            },
        )
        return {
            "schemaVersion": "unified-runtime-shadow-result.v1",
            "authorityMode": "shadow",
            "runnerEnvironment": "paper",
            "adapterId": adapter_id,
            "status": "captured",
            "artifact": artifact.model_dump(mode="json", by_alias=True, exclude_none=True),
        }
    except Exception as exc:  # Shadow capture must never become execution authority.
        return _failed(exc, adapter_id=adapter_id or None)


__all__ = [
    "capture_paper_runtime_parity_shadow",
    "paper_runtime_profile_configs",
    "project_paper_single_asset_oms_parity",
]
