"""Exact crypto inventory admission using the canonical fill ledger."""

from decimal import Decimal

from ati_shared_sdk.common.schemas.crypto_market import CryptoMarketContract
from ati_shared_sdk.common.schemas.unified_runtime import canonical_decimal_string

from .models import OrderStatus
from .performance_service import PerformanceService


async def admit_crypto_strategy(service, order, submission) -> None:
    market = submission.crypto_market
    state = submission.crypto_state
    instrument = market.instrument.instrument_id
    position = Decimal(state["positionDecimal"])
    account = state["accountId"]
    owner = order.metrics_owner_id
    side = order.side.value
    quantity = Decimal(submission.quantity_decimal)
    spot = market.instrument.asset_class == "CRYPTO_SPOT"
    terminal = {OrderStatus.CANCELLED, OrderStatus.API_CANCELLED, OrderStatus.FILLED, OrderStatus.REJECTED}
    pending = await service._repository.list_close_admission_orders(
        symbol=order.symbol, adapter_id=order.adapter_id, account=account,
    )
    for other in pending:
        if other.id != order.id and other.status not in terminal and other.instrument_id == instrument:
            raise ValueError("crypto_strategy_conflicting_native_order_pending")

    if not submission.reduce_only:
        if spot and side != "BUY":
            raise ValueError("crypto_strategy_spot_entry_must_buy")
        if not spot and position and (position > 0) != (side == "BUY"):
            raise ValueError("crypto_strategy_entry_would_net_native_position")
    if not position and not submission.reduce_only:
        return
    if submission.reduce_only and (not position or (position > 0) != (side == "SELL")):
        raise ValueError("crypto_strategy_exit_does_not_reduce_native_position")

    ledger = await PerformanceService(service._repository).ledger(account=account, adapter_id=order.adapter_id)
    positions = ledger.active_strategy_positions(account=account, instrument=instrument, quantity=position)
    owned = [row for row in positions if row["ownerId"] == owner and row["deploymentId"] == order.deployment_id
             and row["workflowId"] == (order.workflow_id or "") and row["specHash"] == (order.spec_hash or "")]
    if any(row.get("issues") for row in owned):
        raise ValueError("crypto_strategy_inventory_evidence_incomplete")
    if not submission.reduce_only:
        return
    available = abs(position)
    if spot:
        available = min(available, Decimal(state["availableBaseDecimal"]))
    if not owned or quantity > available or quantity > sum(Decimal(row["quantity"]) for row in owned):
        raise ValueError("crypto_strategy_exit_exceeds_owned_sellable_inventory")

    links = []
    remaining = quantity
    for row in sorted(owned, key=lambda row: row["openedAt"]):
        for entry in row["entryLinks"]:
            used = min(remaining, Decimal(entry["quantity"]))
            if used > 0:
                links.append({"order_id": entry["order_id"], "quantity": str(used), "strategy_id": owner})
                remaining -= used
    if remaining:
        raise ValueError("crypto_strategy_exit_lot_reservation_unavailable")
    metadata = dict((order.raw_payload or {}).get("metadata") or {})
    requested_scope = metadata.get("strategy_position_scope")
    if requested_scope is not None:
        allowed = {str(link["order_id"]) for link in requested_scope.get("entryLinks", [])}
        if (requested_scope.get("ownerId") != owner or any(str(link["order_id"]) not in allowed for link in links)
                or any(row["positionId"] != requested_scope.get("positionId") for row in owned)):
            raise ValueError("crypto_strategy_exit_lot_scope_changed")
    metadata["performanceEntryLinks"] = links
    order.raw_payload = {**(order.raw_payload or {}), "metadata": metadata}
    order.entry_order_links = links
    await service._repository.update_fields(order.id, {"raw_payload": order.raw_payload, "entry_order_links": links})


async def restore_crypto_exit_market(service, submission, metadata):
    """Recover the signed market from the exact entry links retained by Risk."""
    scope = metadata.get("strategy_position_scope") or {}
    links = scope.get("entryLinks") or []
    if not links:
        return
    records = [await service._repository.get_by_id(int(link["order_id"])) for link in links]
    if any(record is None for record in records):
        raise ValueError("crypto_strategy_exit_source_order_unavailable")
    contracts = [((record.raw_payload or {}).get("metadata") or {}).get("cryptoStrategyMarket")
                 for record in records]
    if not any(contracts):
        return
    market = CryptoMarketContract.model_validate(contracts[0])
    if any(CryptoMarketContract.model_validate(contract) != market for contract in contracts):
        raise ValueError("crypto_strategy_exit_market_conflict")
    for record in records:
        if (record.instrument_id != market.instrument.instrument_id or record.metrics_owner_id != scope.get("ownerId")
                or record.deployment_id != submission.deployment_id or record.spec_hash != submission.spec_hash):
            raise ValueError("crypto_strategy_exit_source_order_scope_mismatch")
    step = Decimal(market.instrument.quantity_step)
    requested = Decimal(str(submission.quantity))
    # Use the original lot bounds and quantize down for EE percentage reductions.
    bounded = min(requested, sum(Decimal(link["quantity"]) for link in links))
    remainder = bounded % step
    quantity = market.validate_quantity(canonical_decimal_string(bounded - remainder))
    submission.quantity = float(quantity)
    submission.quantity_decimal = quantity
    submission.crypto_market = market
    submission.sec_type = "CRYPTO_SPOT" if market.quantity_unit == "BASE" else "CRYPTO_PERPETUAL"
    submission.tif = "GTC"
    new_metadata = {**metadata, "cryptoStrategyMarket": market.model_dump(by_alias=True, mode="json", exclude_none=True)}
    submission.raw_payload = {**(submission.raw_payload or {}), "metadata": new_metadata}


async def owned_crypto_positions(service, symbol: str) -> dict | None:
    """Read exact inventory for the qualified current crypto product."""
    from .performance_service import decoded

    row = await service._repository.fetch_one(
        "SELECT raw_payload FROM orders WHERE symbol = ? AND asset_class IN ('CRYPTO_SPOT', 'CRYPTO_PERPETUAL') "
        "AND is_deleted = 0 AND JSON_EXTRACT(raw_payload, '$.metadata.cryptoStrategyMarket') IS NOT NULL "
        "ORDER BY id DESC LIMIT 1",
        (symbol.upper(),),
    )
    if not row:
        return None
    raw = (decoded(row["raw_payload"], {}).get("metadata") or {})["cryptoStrategyMarket"]
    market = CryptoMarketContract.model_validate(raw)
    if market.execution_symbol != symbol.upper():
        raise ValueError("crypto_strategy_position_product_mismatch")
    client = await service._ensure_ib_client()
    state = await client.crypto_strategy_market(raw)
    account = state["accountId"]
    adapter, _ = await service._active_adapter_identity()
    ledger = await PerformanceService(service._repository).ledger(account=account, adapter_id=adapter)
    instrument = market.instrument.instrument_id
    return {
        "schemaVersion": "strategy-positions.v1",
        "ledgerRevision": ledger.revision,
        "positions": ledger.active_strategy_positions(account=account, instrument=instrument, quantity=state["positionDecimal"]),
    }
