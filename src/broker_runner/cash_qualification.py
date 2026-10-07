"""Scoped stock qualification using the current adapter's native contract reads."""

from datetime import datetime, timedelta, timezone

from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest, utc_string
from ati_shared_sdk.common.options.cash_exposure import CashInstrumentEvidence
from ati_shared_sdk.common.options.errors import require


async def qualify_cash_stock(runtime, request):
    scope = runtime.scope(request.context)
    active, _ = await runtime.verified_account(scope)
    started = datetime.now(timezone.utc)
    rows = await active.request_contract_details(dict(symbol=request.symbol, secType="STK",
        exchange=request.exchange, currency=request.currency))
    checked, _ = await runtime.guard(scope)
    require(checked is active, "EXECUTION_TARGET_CHANGED", "Adapter changed during stock qualification.")
    require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict),
            "EXPOSURE_ESTIMATE_UNAVAILABLE", "Stock qualification must resolve one native contract.")
    details = rows[0]
    contract = details.get("contract", details)
    require(isinstance(contract, dict) and
            (contract.get("symbol"), contract.get("secType"), contract.get("currency")) ==
            (request.symbol, "STK", "USD"), "EXPOSURE_ESTIMATE_UNAVAILABLE", "Native stock identity differs from the request.")
    # Admit whole shares here. Fractional quantity support is not inferred from
    # a broker name or a missing native increment.
    step = "1"
    if request.context.broker == "ALPACA":
        native_id = contract.get("assetId")
        require(contract.get("tradable") is True and isinstance(native_id, str) and bool(native_id),
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "Alpaca must return a tradable native asset ID.")
    else:
        native_id = contract.get("conId")
        require(type(native_id) is int and native_id > 0, "EXPOSURE_ESTIMATE_UNAVAILABLE", "IB must return an exact conId.")
        native_step = decimal_value(str(details.get("sizeIncrement", "1")))
        minimum = decimal_value(str(details.get("minSize", "1")))
        require(native_step > 0 and minimum > 0 and minimum <= 1 and decimal_value("1") % native_step == 0,
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "Native stock size rules do not support whole shares.")
    increments = details.get("priceIncrements")
    if increments is not None:
        require(isinstance(increments, list) and bool(increments), "EXPOSURE_ESTIMATE_UNAVAILABLE", "Native price increments are unavailable.")
        bands = [(decimal_value(str(item["lowEdge"])), decimal_value(str(item["increment"]))) for item in increments]
        require(all(edge >= 0 and tick > 0 for edge, tick in bands) and len({edge for edge, _ in bands}) == len(bands),
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "Native price increments are invalid.")
        applicable = sorted((edge, tick) for edge, tick in bands if edge <= decimal_value(request.limit_price))
        require(bool(applicable), "EXPOSURE_ESTIMATE_UNAVAILABLE", "Native price rules do not cover this limit.")
        tick = applicable[-1][1]
    else:
        require(details.get("minTick") is not None, "EXPOSURE_ESTIMATE_UNAVAILABLE", "Native minimum tick is required.")
        tick = decimal_value(str(details["minTick"]))
    return CashInstrumentEvidence(context=request.context, instrument_id=f"{request.context.broker}:{native_id}",
        symbol=request.symbol, asset_class="US_EQUITY", currency="USD", multiplier="1", quantity_step=step,
        price_step=decimal_string(tick), source_ref="native_" + digest([request.model_dump(mode="json"), details]),
        as_of=utc_string(started), expires_at=utc_string(started + timedelta(seconds=30)))
