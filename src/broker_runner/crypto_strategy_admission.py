"""Resolve a signed strategy's market against the active Runner connection."""

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from ati_shared_sdk.common.broker.errors import BrokerError
from ati_shared_sdk.common.schemas.crypto_market import CryptoMarketContract
from ati_shared_sdk.common.schemas.multi_asset_oms import BrokerOrderRequestV2


def verify_strategy_order(
    request: BrokerOrderRequestV2, market: CryptoMarketContract, state: Mapping[str, Any],
) -> None:
    spot = market.quantity_unit == "BASE"
    closing = request.side == "SELL" if spot else request.reduce_only
    try:
        quantity = market.validate_quantity(request.quantity_decimal)
        if not closing and quantity != market.fixed_quantity:
            raise ValueError("Open quantity differs from the signed spec")
        if request.limit_price_decimal and Decimal(request.limit_price_decimal) % Decimal(market.instrument.tick_size):
            raise ValueError("Limit price is outside the signed grid")
        if closing and spot and Decimal(quantity) > Decimal(state["availableBaseDecimal"]):
            raise ValueError("Sell quantity exceeds available spot balance")
    except (ValueError, KeyError, InvalidOperation) as exc:
        raise BrokerError(str(exc), code="crypto_strategy_order_mismatch") from exc


async def strategy_market_state(adapter: Any, target: str, market: CryptoMarketContract) -> dict[str, Any]:
    instrument = market.instrument
    metadata_reader = getattr(adapter, "market_metadata_v2", None)
    state_reader = getattr(adapter, "strategy_market_state_v1", None)
    if not callable(metadata_reader) or not callable(state_reader):
        raise BrokerError("Crypto strategy market is unavailable", code="crypto_strategy_market_unavailable")
    rows = await metadata_reader(target)
    row = next((row for row in rows if row.get("instrumentId") == instrument.instrument_id), None)
    if not row or row.get("nativeInstrumentId") != market.native_instrument_id:
        raise BrokerError("Actual crypto order book differs from the signed market", code="crypto_strategy_market_mismatch")
    spot = instrument.asset_class == "CRYPTO_SPOT"
    sizes = {
        "tickSize": instrument.tick_size,
        "lotSize" if spot else "quantityStep": instrument.quantity_step,
        "minSize" if spot else "minimumQuantity": instrument.minimum_quantity,
    }
    if not spot:
        sizes["contractMultiplier"] = instrument.contract_multiplier
        if row.get("settlementCurrency") != instrument.settlement_currency:
            raise BrokerError("Actual crypto settlement currency differs from the signed market",
                              code="crypto_strategy_market_mismatch")
    if any(not row.get(key) or Decimal(str(row[key])) != Decimal(value) for key, value in sizes.items()):
        raise BrokerError("Actual crypto market precision differs from the signed market",
                          code="crypto_strategy_market_mismatch")
    state = await state_reader(target, instrument.instrument_id)
    if not state.get("accountId") or state.get("executionTargetId") != target:
        raise BrokerError("Crypto execution account identity is unavailable", code="crypto_strategy_account_unavailable")
    return {**state, "instrumentId": instrument.instrument_id, "metadataHash": row.get("metadataHash")}
