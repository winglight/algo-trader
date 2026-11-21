"""Adapt Orders' native lot projection to independent strategy EE contexts."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import math
from typing import Any

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.orders import OrderSide


def projection_supported(service: Any) -> bool:
    return callable(getattr(service._orders_client, "strategy_positions", None))


def invalidate(service: Any, symbol: str | None = None) -> None:
    cache = getattr(service, "_native_position_cache", {})
    for key in list(cache):
        if not symbol or key[0] == symbol.upper():
            cache.pop(key, None)


async def contexts(service: Any, context: PositionRiskContext, *, refresh: bool = False):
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
    else:
        payload = await service._orders_client.strategy_positions(context.symbol)
        if payload.get("schemaVersion") != "strategy-positions.v1" or not isinstance(payload.get("positions"), list):
            raise ValueError("strategy_position_projection_unavailable")
        rows = [row for row in payload["positions"]
                if row.get("account") == context.account and row.get("symbol", "").upper() == context.symbol.upper()
                and ((str(row.get("contractId")) == str(context.contract_id))
                     if context.contract_id is not None else
                     (str(row.get("localSymbol") or "").upper() == str(context.local_symbol or "").upper()))]
        quantities = [float(row["quantity"]) * (1 if row["side"] == "LONG" else -1) for row in rows]
        if any(row.get("issues") for row in rows):
            raise ValueError("strategy_position_native_evidence_incomplete")
        if (any(not math.isfinite(value) for value in quantities)
                or abs(sum(quantities) - context.quantity) > service._exit_position_epsilon):
            raise ValueError("strategy_position_projection_not_converged")
        # Native netting accounts cannot execute a reduction of a logical lot
        # in the opposite direction without increasing the broker's exposure.
        if any(value * context.quantity <= 0 for value in quantities):
            raise ValueError("strategy_position_opposing_inventory_unresolved")
        cache[key] = (signature, now, rows)
    result = []
    registry = service._spec_runtime_registry
    for row in rows:
        owner = registry.resolve_by_strategy_identity(symbol=context.symbol, identities=[row["ownerId"]])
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
    from .copilot_trail_mode import mode_override
    from .position_protection import (
        MANUAL_RECORD, editable, ee_state, is_copilot_protection, manual_levels, trailing_points,
    )
    result = []
    for position in await service._state_store.list_positions():
        if position.symbol.upper() != symbol.upper() or not position.quantity:
            continue
        price = await service._state_store.get_price(symbol, local_symbol=position.local_symbol,
                                                     contract_id=position.contract_id)
        base = PositionRiskContext(symbol=symbol, quantity=position.quantity, avg_cost=position.avg_cost,
            account=position.account, local_symbol=position.local_symbol, contract_id=position.contract_id,
            market_price=price.best_price() if price else None)
        await service._ensure_spec_position_management_for_context(base)
        for context in await contexts(service, base):
            record = service._resolve_spec_exit_record_for_position(context, require_attribution=True)
            if record is None:
                continue
            can_edit = editable(context, record) and position.sec_type in {"FUT", "STK"}
            trailing = bool(trailing_points(record))
            trail_mode = None
            atr = atr_timeframe = entry_atr = initial_stop = None
            if record is MANUAL_RECORD:
                levels = await manual_levels(service, context)
                sl, tp = levels.get("sl"), levels.get("tp")
            else:
                from .entry_references import restore as restore_entry_references
                async with service._lock if is_copilot_protection(record) else nullcontext():
                    await service._restore_spec_ee_state(record=record, context=context)
                    await restore_entry_references(service, record, context)
                    state = ee_state(service, record, context)
                    mode_state = mode_override(state) if is_copilot_protection(record) else None
                    levels = (await service._position_protection.levels(context)
                              if can_edit and not trailing and mode_state is None else {})
                    if can_edit and is_copilot_protection(record):
                        enabled, revision = mode_state or (trailing, 0)
                        trail_mode = {"enabled": enabled, "revision": revision}
                    entry_atr, initial_stop = state.risk.initial_atr, state.risk.initial_stop_price
                    sl = levels.get("sl") or state.risk.current_stop_price or initial_stop
                    tp = levels.get("tp") or state.risk.current_take_profit_price or state.risk.initial_take_profit_price
                    preview_state = state.model_copy(deep=True)
                atr = await service._spec_atr_value(record, symbol, context)
                atr_timeframe = service._spec_ee_atr_timeframe(record)
                preview = initialize_ee_entry_protection(record.exit_engine_spec, preview_state,
                    atr=atr, timeframe=atr_timeframe)
                sl = sl or preview["stopLoss"]
                tp = tp or preview["takeProfit"]
            _, mode = await service._position_protection.routing(context)
            result.append({"position_id": context.position_lifecycle_id, "owner_id": context.position_owner_id,
                "deployment_id": record.metadata.get("deploymentId"),
                "strategy_name": context.position_owner_name or context.position_owner_id,
                "position_qty": context.quantity, "avg_cost": context.avg_cost,
                "position_opened_at": context.position_opened_at.isoformat(),
                "local_symbol": context.local_symbol, "contract_id": context.contract_id,
                "atr_value": atr, "atr_timeframe": atr_timeframe, "entry_atr_value": entry_atr,
                "initial_stop_loss_price": initial_stop, "stop_loss_price": sl, "take_profit_price": tp,
                "price_editable": can_edit, "stop_loss_execution": mode,
                "confirmed_stop_price": service._position_protection.confirmed(context),
                **({"copilot_trail": trail_mode} if trail_mode is not None else {})})
    return result
