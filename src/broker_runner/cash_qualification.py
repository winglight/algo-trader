"""Scoped qualification consumes only normalized adapter instrument facts."""

from datetime import datetime, timedelta, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.cash_control import CashStockQualification
from algo_trader_broker_sdk.options import option_from_payload
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.cash_exposure import CashInstrumentEvidence
from ati_shared_sdk.common.options.errors import require


async def qualify_cash_stock(runtime, request):
    scope = runtime.scope(request.context)
    active, _ = await runtime.verified_account(scope)
    started = datetime.now(timezone.utc)
    qualify = getattr(active, 'qualify_cash_stock', None)
    require(callable(qualify), 'EXPOSURE_ESTIMATE_UNAVAILABLE', 'Adapter does not implement stock qualification.')
    result = await qualify(dict(symbol=request.symbol, secType='STK', exchange=request.exchange,
                                currency=request.currency), limit_price=request.limit_price)
    checked, _ = await runtime.guard(scope)
    require(checked is active, 'EXECUTION_TARGET_CHANGED', 'Adapter changed during stock qualification.')
    require(type(result) is CashStockQualification, 'EXPOSURE_ESTIMATE_UNAVAILABLE', 'Invalid normalized stock qualification.')
    result = option_from_payload(CashStockQualification, dataclass_to_payload(result))
    manifest = active.manifest()
    require(result.provider_id == request.context.broker == manifest.provider_id and
            manifest.environment == request.context.environment and
            (result.symbol, result.currency, result.quantity_step) == (request.symbol, request.currency, '1'),
            'EXPOSURE_ESTIMATE_UNAVAILABLE', 'Qualification changed its provider, account environment or stock identity.')
    return CashInstrumentEvidence(context=request.context, instrument_id=result.instrument_id,
        symbol=result.symbol, asset_class='US_EQUITY', currency=result.currency, multiplier='1',
        quantity_step=result.quantity_step, price_step=result.price_step,
        source_ref='native_' + digest([request.model_dump(mode='json'), dataclass_to_payload(result)]),
        as_of=utc_string(started), expires_at=utc_string(started + timedelta(seconds=30)))
