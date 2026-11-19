"""Native lot ownership for strategy reductions, using Orders' canonical replay."""
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from .performance_service import PerformanceService


class StrategyPositionError(ValueError):
    pass


async def current_owned_positions(service: Any, ledger: Any, order: Any, *, quantity=None, account=None):
    account = account or order.account
    if quantity is None:
        fingerprint = str(order.contract_fingerprint or "")
        contract_id = service._safe_int(fingerprint[6:]) if fingerprint.startswith("conid:") else None
        position = await service._load_open_position(symbol=order.symbol, account=order.account,
            contract_id=contract_id, local_symbol=order.local_symbol)
        quantity = getattr(position, "position", 0) if position is not None else 0
        account = account or getattr(position, "account", None)
    instrument = order.contract_fingerprint or order.local_symbol
    if not instrument:
        raise StrategyPositionError("strategy_position_contract_identity_required")
    try:
        return ledger.active_strategy_positions(account=account, instrument=instrument, quantity=quantity)
    except ValueError as exc:
        raise StrategyPositionError(str(exc)) from exc


async def admit_strategy_entry(service: Any, order: Any) -> None:
    """An opposite entry cannot net somebody else's native or pending inventory."""
    if not str(getattr(order, "metrics_owner_id", None) or "").startswith(("spec-deployment:", "copilot-plan:", "screener-binding:")):
        return
    from .models import OrderStatus
    from .service import _is_auto_inactive_zombie_reason
    if str(order.sec_type or "").upper() in {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"}:
        return  # These adapters retain their existing native position-mode policy.
    effect = getattr(order.position_effect, "value", order.position_effect)
    if effect not in {"OPEN", "REVERSE"}:
        return
    side = getattr(order.side, "value", order.side)
    terminal = {OrderStatus.CANCELLED, OrderStatus.API_CANCELLED, OrderStatus.FILLED,
                OrderStatus.REJECTED, OrderStatus.INACTIVE}
    for other in await service._repository.list_close_admission_orders(
            symbol=order.symbol, adapter_id=order.adapter_id, account=order.account):
        resolved_terminal = other.status in terminal and not _is_auto_inactive_zombie_reason(other.rejection_reason)
        if (other.id == order.id or resolved_terminal or other.reduce_only or service._order_is_exit_submission(other)
                or getattr(other.side, "value", other.side) == side
                or other.metrics_owner_id == order.metrics_owner_id
                or not service._same_close_contract(order, other)):
            continue
        raise StrategyPositionError("strategy_entry_conflicts_with_other_owner_pending_order")
    fingerprint = str(order.contract_fingerprint or "")
    position = await service._load_open_position(symbol=order.symbol, account=order.account,
        contract_id=service._safe_int(fingerprint[6:]) if fingerprint.startswith("conid:") else None,
        local_symbol=order.local_symbol)
    if position is None:
        return  # A broker-confirmed flat instrument has no native allocation to consume.
    ledger = await PerformanceService(service._repository).ledger(account=position.account, adapter_id=order.adapter_id)
    for row in await current_owned_positions(service, ledger, order, quantity=position.position, account=position.account):
        matches_contract = ((not order.contract_fingerprint and not order.local_symbol)
                            or row["instrumentId"] == order.contract_fingerprint
                            or (row.get("contractId") is not None and order.contract_fingerprint == f"conid:{row['contractId']}")
                            or (order.local_symbol and row["localSymbol"].upper() == order.local_symbol.upper()))
        if (row["symbol"].upper() == order.symbol.upper() and matches_contract
                and row["ownerId"] == order.metrics_owner_id
                and (row["workflowId"] != order.workflow_id or row["specHash"] != order.spec_hash)):
            raise StrategyPositionError("strategy_entry_opening_spec_version_changed")
        if (row["symbol"].upper() == order.symbol.upper() and matches_contract
                and row["ownerId"] != order.metrics_owner_id
                and row["side"] != ("LONG" if side == "BUY" else "SHORT")):
            raise StrategyPositionError("strategy_entry_would_net_other_owner_position")


async def owned_close_scope(service: Any, order: Any, scope: Mapping[str, Any], *, quantity=None) -> dict[str, Any]:
    if not isinstance(scope, Mapping):
        raise StrategyPositionError("strategy_position_scope_invalid")
    ledger = await PerformanceService(service._repository).ledger(
        account=order.account, adapter_id=order.adapter_id)
    rows = [row for row in await current_owned_positions(service, ledger, order, quantity=quantity)
            if row["positionId"] == scope.get("positionId")]
    if len(rows) != 1:
        raise StrategyPositionError("strategy_position_lifecycle_closed")
    row = rows[0]
    if row.get("issues"):
        raise StrategyPositionError("strategy_position_native_evidence_incomplete")
    if (row["ownerId"] != scope.get("ownerId") or row["ownerId"] != order.metrics_owner_id
            or row["deploymentId"] != order.deployment_id
            or (row["workflowId"] or None) != (order.workflow_id or None)
            or (row["specHash"] or None) != (order.spec_hash or None)
            or row["symbol"].upper() != order.symbol.upper()
            or row["account"] != order.account
            or (order.local_symbol and row["localSymbol"].upper() != order.local_symbol.upper())
            or (order.contract_fingerprint and row["instrumentId"] != order.contract_fingerprint
                and order.contract_fingerprint != f"conid:{row.get('contractId')}")):
        raise StrategyPositionError("strategy_position_owner_mismatch")
    side = getattr(order.side, "value", order.side)
    if side != ("SELL" if row["side"] == "LONG" else "BUY"):
        raise StrategyPositionError("strategy_position_close_side_mismatch")
    available = {str(link["order_id"]): Decimal(str(link["quantity"])) for link in row["entryLinks"]}
    requested = scope.get("entryLinks")
    if not isinstance(requested, list) or not requested:
        raise StrategyPositionError("strategy_position_entry_links_required")
    # Exhausted original lots contribute zero; additions after this decision
    # cannot increase its allocation or retarget it to a different lifecycle.
    links = []
    seen = set()
    for link in requested:
        if not isinstance(link, Mapping):
            raise StrategyPositionError("strategy_position_entry_links_invalid")
        identifier = str(link.get("order_id") or "")
        try:
            value = Decimal(str(link.get("quantity")))
        except InvalidOperation as exc:
            raise StrategyPositionError("strategy_position_entry_links_invalid") from exc
        if not identifier or identifier in seen or not value.is_finite() or value <= 0:
            raise StrategyPositionError("strategy_position_entry_links_invalid")
        seen.add(identifier)
        value = min(value, available.get(identifier, Decimal(0)))
        if value > 0:
            links.append({"order_id": identifier, "quantity": float(value),
                          "strategy_id": row["ownerId"], "opened_at": row["openedAt"]})
    if not links:
        raise StrategyPositionError("strategy_position_original_lots_exhausted")
    return {**row, "entryLinks": links, "quantity": sum(link["quantity"] for link in links)}
