"""Adapt Orders' native lot projection to independent strategy EE contexts."""
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import math
from typing import Any

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.pricing_defaults import normalize_stop_order_price
from ati_shared_sdk.common.strategy_orders_api import OrdersClientResponseError


class RecentOwnershipFailure(OrdersClientResponseError):
    """Reuse a recent negative observation without treating the account as flat."""


class PositionProjectionPending(ValueError):
    """Orders and Account have not yet converged on the same net position."""


_MISSING_BOUNDARY = "strategy_position_flat_boundary_unavailable"
_TRANSIENT_OWNERSHIP_READ_ERRORS = {
    "ACCOUNT_SCOPE_UNAVAILABLE": {"UPSTREAM_UNAVAILABLE", "PROVIDER_TIMEOUT"},
    "STRATEGY_POSITIONS_BROKER_UNAVAILABLE": {"timeout", "unavailable"},
}


def projection_supported(service: Any) -> bool:
    return callable(getattr(service._orders_client, "strategy_positions", None))


def invalidate(service: Any, symbol: str | None = None) -> None:
    service._native_position_cache = {
        key: value for key, value in getattr(service, "_native_position_cache", {}).items()
        if symbol and key[0] != symbol.upper()
    }


def presentation_scope(payload):
    identity = payload.get("presentationScope") if isinstance(payload, Mapping) else None
    if not isinstance(identity, Mapping) or identity.get("schemaVersion") != "strategy-position-presentation-scope.v1":
        return None
    environment = identity.get("brokerEnvironment")
    if not isinstance(environment, str) or environment not in ("PAPER", "LIVE"):
        return None
    values = [identity.get(key) for key in ("brokerAccountId", "brokerProfileId", "accountFingerprint")]
    if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
        return None
    digest = values[2]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        return None
    return {"schemaVersion": "strategy-position-presentation-scope.v1",
            "brokerAccountId": values[0], "brokerProfileId": values[1],
            "accountFingerprint": digest, "brokerEnvironment": environment}


def matches_presentation_account(identity, context):
    return (isinstance(context.account, str) and bool(context.account)
            and sha256(context.account.encode()).hexdigest() == identity["accountFingerprint"])


def _safe_price(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


def _working_broker_price(context, proof):
    if (not isinstance(proof, Mapping)
            or proof.get("contractId") != context.contract_id
            or proof.get("positionId") != context.position_lifecycle_id
            or proof.get("ownerId") != context.position_owner_id
            or proof.get("status") not in ("Submitted", "PreSubmitted")
            or proof.get("side") != ("SELL" if context.quantity > 0 else "BUY")
            or _safe_price(proof.get("remainingQuantity")) != abs(context.quantity)):
        return None
    try:
        at = datetime.fromisoformat(proof.get("observedAt"))
    except (TypeError, ValueError):
        return None
    if at.utcoffset() is None or not 0 <= (datetime.now(timezone.utc) - at).total_seconds() < 5:
        return None
    return _safe_price(proof.get("price"))


def confirmed_projection(context, identity, *, mode, risk_stop, risk_target, saved_stop=None,
                         last_recorded_stop=None, working_broker_stop=None):
    if (not identity or not matches_presentation_account(identity, context)
            or not isinstance(context.contract_id, int) or isinstance(context.contract_id, bool) or context.contract_id <= 0
            or not context.position_lifecycle_id or not context.position_opened_at):
        return {}
    sl = _safe_price(risk_stop) if mode == "risk_market" else (
        _working_broker_price(context, working_broker_stop) if mode == "broker_stp" else None
    )
    tp = _safe_price(risk_target)
    saved = _safe_price(saved_stop)
    projection = {"stop_loss_price": sl, "take_profit_price": tp,
                  "stop_loss_source": mode if sl is not None else None,
                  "take_profit_source": "risk_trigger" if tp is not None else None}
    if saved is not None and (sl is None or not math.isclose(saved, sl, rel_tol=0, abs_tol=1e-9)):
        projection["saved_unconfirmed_stop_loss_price"] = saved
    last_stop = _safe_price(last_recorded_stop)
    if last_stop is not None and mode == "broker_stp":
        projection["last_recorded_stop_loss_price"] = last_stop
    return {"broker_account_id": identity["brokerAccountId"], "broker_profile_id": identity["brokerProfileId"],
            "broker_environment": identity["brokerEnvironment"], "confirmed_protection": projection}


async def contexts(service: Any, context: PositionRiskContext, *, refresh: bool = False,
                   display_scope=None):
    """Read a projection, verify its net coverage, then preserve each native cycle."""
    cache = getattr(service, "_native_position_cache", None)
    if cache is None:
        cache = service._native_position_cache = {}
    key = (context.symbol.upper(), context.account, context.contract_id, context.local_symbol)
    signature = (context.quantity, context.avg_cost)
    now = datetime.now(timezone.utc)
    cached = cache.get(key)
    if not refresh and cached and cached[0] == signature and (now - cached[1]).total_seconds() < 5:
        rows = cached[2]
        if rows is None:
            raise RecentOwnershipFailure(503, cached[3])
        identity = cached[3] if len(cached) > 3 else None
    else:
        try:
            payload = await service._orders_client.strategy_positions(context.symbol)
        except OrdersClientResponseError as exc:
            detail = exc.detail
            if exc.status_code == 503:
                if detail == _MISSING_BOUNDARY:
                    cache[key] = (signature, now, None, detail)
                elif isinstance(detail, Mapping):
                    code, reason = detail.get("code"), detail.get("reason")
                    if (isinstance(code, str) and isinstance(reason, str)
                            and reason in _TRANSIENT_OWNERSHIP_READ_ERRORS.get(code, ())):
                        cache[key] = (signature, now, None, dict(detail))
            raise
        if (not isinstance(payload, Mapping) or payload.get("schemaVersion") != "strategy-positions.v1"
                or not isinstance(payload.get("positions"), list)):
            raise ValueError("strategy_position_projection_unavailable")
        identity = presentation_scope(payload)
        if (display_scope is not None and identity is not None
                and not matches_presentation_account(identity, context)):
            return []  # Summary only: never let an unrelated account borrow this ledger.
        rows = [row for row in payload["positions"]
                if row.get("account") == context.account and row.get("symbol", "").upper() == context.symbol.upper()
                and ((str(row.get("contractId")) == str(context.contract_id))
                     if context.contract_id is not None else
                     (str(row.get("localSymbol") or "").upper() == str(context.local_symbol or "").upper()))]
        quantities = [float(row["quantity"]) * (1 if row["side"] == "LONG" else -1) for row in rows]
        if any(row.get("issues") for row in rows):
            raise ValueError("strategy_position_native_evidence_incomplete")
        net_quantity = sum(quantities)
        if not math.isfinite(net_quantity) or not math.isfinite(context.quantity):
            raise ValueError("strategy_position_projection_not_converged")
        if abs(net_quantity - context.quantity) > service._exit_position_epsilon:
            raise PositionProjectionPending("strategy_position_projection_not_converged")
        # Native netting accounts cannot execute a reduction of a logical lot
        # in the opposite direction without increasing the broker's exposure.
        if any(value * context.quantity <= 0 for value in quantities):
            raise ValueError("strategy_position_opposing_inventory_unresolved")
        # Keep the proof and lots atomically together on the pre-existing
        # short TTL. Nothing reads new account/protection facts on cache hits.
        if service._native_position_cache is cache:
            cache[key] = (signature, now, rows, identity)
        else:
            # An order or binding changed while this read was in flight.
            rows = [{k: v for k, v in row.items() if k != "workingBrokerStop"} for row in rows]
    if display_scope is not None and identity is not None:
        if not matches_presentation_account(identity, context):
            return []
        display_scope.update(identity)
    if display_scope is not None and identity is not None:
        last_stops = {
            row["positionId"]: row["lastManagedStopPrice"] for row in rows
            if row.get("ownerId") == "MANUAL" and row.get("positionId") and _safe_price(row.get("lastManagedStopPrice")) is not None
        }
        if last_stops:
            display_scope["lastManualStops"] = last_stops
        working_stops = {row["positionId"]: row["workingBrokerStop"]
                         for row in rows if row.get("positionId") and row.get("workingBrokerStop")}
        if working_stops:
            display_scope["workingBrokerStops"] = working_stops
    result = []
    registry = service._spec_runtime_registry
    for row in rows:
        owner = registry.resolve_by_strategy_identity(symbol=context.symbol, identities=[row["ownerId"]],
                                                      include_without_ee=True)
        manual = (row["ownerId"] == "MANUAL" and not row.get("deploymentId")
                  and not row.get("workflowId") and not row.get("specHash"))
        if owner is None and not manual:
            continue  # Manual/stopped/unattributed inventory never borrows a running SPEC.
        if not manual and (row.get("workflowId") != owner.workflow_id or row.get("specHash") != owner.spec_hash):
            service._append_exit_log(symbol=context.symbol, event="exit.ownership.unavailable", level="ERROR",
                                     details={"reason": "opening_spec_version_unavailable", "owner_id": row["ownerId"]})
            continue
        quantity = float(row["quantity"]) * (1 if row["side"] == "LONG" else -1)
        result.append(replace(context, quantity=quantity, avg_cost=float(row["avgCost"]),
            position_owner_id=row["ownerId"], position_owner_name=row["strategyName"], position_lifecycle_id=row["positionId"],
            position_workflow_id=row.get("workflowId"), position_spec_hash=row.get("specHash"),
            position_opened_at=service._parse_datetime_value(row["openedAt"]),
            position_entry_links=tuple(row["entryLinks"]), atr_value=None))
    return result


def scope(context: PositionRiskContext) -> dict[str, Any]:
    return {"positionId": context.position_lifecycle_id, "ownerId": context.position_owner_id,
            "entryLinks": list(context.position_entry_links)}


async def prepare(service: Any, pending: Any):
    """Keep the selected strategy quantity through Risk's generic order queue."""
    metadata = (pending.submission.raw_payload or {}).get("metadata") or {}
    selected = metadata["strategy_position_scope"]
    store = service._state_store
    position = await store.get_position(pending.submission.symbol,
        local_symbol=pending.submission.local_symbol,
        contract_id=service._to_int((pending.event.metrics or {}).get("contract_id")))
    if position is None:
        return False, "position_unavailable", pending.submission.account
    context = PositionRiskContext(symbol=position.symbol, quantity=position.quantity, avg_cost=position.avg_cost,
        account=position.account, local_symbol=position.local_symbol, contract_id=position.contract_id)
    try:
        candidates = await contexts(service, context, refresh=True)
    except Exception:
        return False, "strategy_position_projection_unavailable", position.account
    candidate = next((row for row in candidates if row.position_lifecycle_id == selected["positionId"]
                      and row.position_owner_id == selected["ownerId"]), None)
    if candidate is None:
        return False, "strategy_position_lifecycle_closed", position.account
    expected_side = OrderSide.SELL if candidate.quantity > 0 else OrderSide.BUY
    if pending.submission.side != expected_side:
        return False, "strategy_position_close_side_mismatch", position.account
    pending.submission.quantity = min(pending.submission.quantity, abs(candidate.quantity))
    service._apply_position_contract_to_submission(pending.submission, position)
    service._apply_risk_exit_route(pending.submission, sec_type=position.sec_type, exchange=position.exchange)
    pending.submission.account = position.account
    return True, None, position.account


async def summary(service: Any, symbol: str) -> list[dict[str, Any]]:
    """Read each lifecycle's executable state, without evaluating exits in a UI read."""
    from ati_shared_sdk.common.ee_engine import initialize_ee_entry_protection
    from . import asset_exit_fallback
    from .copilot_trail_mode import mode_override
    from .position_protection import (
        MANUAL_RECORD, editable, ee_state, is_copilot_protection, manual_levels, trailing_points,
    )
    result = []
    current_positions = await service._state_store.list_positions()
    for position in current_positions:
        if position.symbol.upper() != symbol.upper() or not position.quantity:
            continue
        price = await service._state_store.get_price(symbol, local_symbol=position.local_symbol,
                                                     contract_id=position.contract_id)
        base = PositionRiskContext(symbol=symbol, quantity=position.quantity, avg_cost=position.avg_cost,
            account=position.account, local_symbol=position.local_symbol, contract_id=position.contract_id,
            market_price=price.best_price() if price else None)
        await service._ensure_spec_position_management_for_context(base)
        identity = {}
        for context in await contexts(service, base, display_scope=identity):
            record = service._resolve_spec_exit_record_for_position(context, require_attribution=True)
            if record is None:
                continue
            can_edit = editable(context, record) and position.sec_type in {"FUT", "STK"}
            trailing = bool(trailing_points(record))
            trail_mode = None
            manual_trail = None
            atr = atr_timeframe = entry_atr = initial_stop = None
            if record is MANUAL_RECORD:
                levels = await manual_levels(service, context)
                sl, tp = risk_stop, risk_target = levels.get("sl"), levels.get("tp")
                saved_stop = risk_stop
                if can_edit and risk_stop is not None and risk_target is not None:
                    manual_trail = {"enabled": bool(levels.get("trail_enabled")),
                                    "revision": int(levels.get("trail_revision", 0))}
            elif record.exit_engine_spec is None or not record.exit_engine_spec.enabled:
                sl = tp = saved_stop = risk_stop = risk_target = None
            else:
                from .entry_references import restore as restore_entry_references
                async with service._lock if is_copilot_protection(record) else nullcontext():
                    await service._restore_spec_ee_state(record=record, context=context)
                    await restore_entry_references(service, record, context)
                    state = ee_state(service, record, context)
                    mode_state = mode_override(state) if is_copilot_protection(record) else None
                    if is_copilot_protection(record):
                        await service._position_protection.apply_copilot_levels(record, context)
                    if can_edit and is_copilot_protection(record):
                        enabled, revision = mode_state or (trailing, 0)
                        trail_mode = {"enabled": enabled, "revision": revision}
                    entry_atr, initial_stop = state.risk.initial_atr, state.risk.initial_stop_price
                    sl = state.risk.current_stop_price or state.risk.effective_stop_price or initial_stop
                    tp = state.risk.manual_take_profit_price or state.risk.current_take_profit_price or state.risk.initial_take_profit_price
                    # Read only real lifecycle EE state, not the chart
                    # estimates initialized on the detached copy below.
                    risk_stop, risk_target = sl, tp
                    saved_stop = risk_stop
                    preview_state = state.model_copy(deep=True)
                atr = await service._spec_atr_value(record, symbol, context)
                atr_timeframe = service._spec_ee_atr_timeframe(record)
                preview = initialize_ee_entry_protection(record.exit_engine_spec, preview_state,
                    atr=atr, timeframe=atr_timeframe)
                sl = sl or preview["stopLoss"]
                tp = tp or preview["takeProfit"]
            fallback = await asset_exit_fallback.resolve(service, record, context, position_prices=(sl, tp))
            adapter, mode = await service._position_protection.routing(context)
            if fallback is not None:
                sl, tp = risk_stop, risk_target = asset_exit_fallback.displayed_prices(service, fallback)
                atr, atr_timeframe = fallback[2].atr_value, fallback[1].get("atr_timeframe")
                saved_stop, mode = None, "risk_market"
            if mode == "broker_stp" and _safe_price(saved_stop) is not None:
                saved_stop = normalize_stop_order_price(
                    saved_stop, symbol=symbol, sec_type=position.sec_type,
                    side="long" if context.quantity > 0 else "short",
                )
            projection = confirmed_projection(
                context, identity, mode=mode if adapter or fallback is not None else None,
                risk_stop=risk_stop, risk_target=risk_target, saved_stop=saved_stop,
                last_recorded_stop=identity.get("lastManualStops", {}).get(context.position_lifecycle_id),
                working_broker_stop=identity.get("workingBrokerStops", {}).get(context.position_lifecycle_id),
            )
            result.append({"position_id": context.position_lifecycle_id, "owner_id": context.position_owner_id,
                "deployment_id": record.metadata.get("deploymentId"),
                "strategy_name": context.position_owner_name or context.position_owner_id,
                "position_qty": context.quantity, "avg_cost": context.avg_cost,
                "position_opened_at": context.position_opened_at.isoformat(),
                "local_symbol": context.local_symbol, "contract_id": context.contract_id,
                "atr_value": atr, "atr_timeframe": atr_timeframe, "entry_atr_value": entry_atr,
                "initial_stop_loss_price": initial_stop, "stop_loss_price": sl, "take_profit_price": tp,
                "exit_level_source": "asset_ee" if fallback is not None else "position",
                **({"asset_exit_rule_id": fallback[0].id} if fallback is not None else {}),
                "price_editable": can_edit, "stop_loss_execution": mode,
                "confirmed_stop_price": projection.get("confirmed_protection", {}).get("stop_loss_price")
                if mode == "broker_stp" else None,
                **projection,
                **({"copilot_trail": trail_mode} if trail_mode is not None else {}),
                **({"manual_trail": manual_trail} if manual_trail is not None else {})})
    return result
