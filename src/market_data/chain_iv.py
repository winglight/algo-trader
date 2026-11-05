"""Research display IV from a retained option quote and a completed stock bar."""
from datetime import time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery, UnderlyingHistoryPage, validate_history
from ati_shared_sdk.common.options.valuation import OptionValuationRequest


async def historical_calibration(service, target, request, quote):
    """Never substitute a current underlying price for a historical option quote."""
    at, now = utc_datetime(quote.as_of), utc_datetime(request.valuation_at)
    require(timedelta(0) <= now-at <= timedelta(hours=36) and
        utc_datetime(request.curve_as_of) <= at and
        all(utc_datetime(item.announced_at) <= at for item in request.dividends),
        'MODEL_IV_MISSING', 'No qualified historical inputs cover the original option quote.')
    covered_from = utc_datetime(request.dividend_coverage_from)
    if covered_from > at:
        # The native US dividend reference applies ex dates at 09:30 ET.
        # Only bridge the overnight interval after the prior close and before
        # the next ex-date boundary. Do not extrapolate across a trading day.
        ny = ZoneInfo('America/New_York')
        prior, present, coverage = (stamp.astimezone(ny) for stamp in (at,now,covered_from))
        require(present.date()-prior.date()==timedelta(days=1) and prior.time()>=time(16)
            and present.time()<time(9,30) and coverage.date()==present.date() and coverage.time()==time(0),
            'MODEL_IV_MISSING', 'Dividend references do not cover the historical calibration window.')
    end = at.replace(second=0,microsecond=0)
    query = UnderlyingHistoryQuery(context=target,underlying=request.contract.underlying,
        time_from=utc_string(end-timedelta(minutes=3)),time_to=utc_string(end),timeframe='1Min')

    async def load(sip):
        wire = (await service.runner._options_http('/underlying/chain-reference-history',query.model_dump(mode='json'))
            if sip else await service.underlying_history(query))
        return validate_history(query,UnderlyingHistoryPage.model_validate(wire))

    cache = getattr(service,'read_cache',None)
    async def sample(sip):
        history=await (cache.read(('chain-iv-bar',sip,digest(query.model_dump(mode='json'))),lambda:load(sip),ttl=60,
            valid=lambda _:True) if cache is not None else load(sip))
        return history,next((bar for bar in reversed(history.bars)
            if timedelta(0)<=at-(utc_datetime(bar.time)+timedelta(minutes=1))<=timedelta(seconds=90)
            and Decimal(bar.close)>0),None)

    history,bar=await sample(False)
    sip=bar is None and target.broker=='ALPACA' and now-end>=timedelta(minutes=16)
    if sip:history,bar=await sample(True)
    require(bar is not None,'MODEL_IV_MISSING','No completed native stock bar is close to the original option quote.')
    calibration = OptionValuationRequest.model_validate({**request.model_dump(mode='json'),
        'underlying_price':bar.close,'valuation_at':quote.as_of,'target_at':quote.as_of,
        'dividend_coverage_from':utc_string(min(covered_from,at)),'compute_greeks':False})
    return calibration,dict(basis='COMPLETED_NATIVE_STOCK_BAR',bar=bar.model_dump(mode='json'),
        underlying_at=utc_string(utc_datetime(bar.time)+timedelta(minutes=1)),option_quote_at=quote.as_of,
        source=history.source,underlying_feed='SIP_HISTORICAL' if sip else 'BROKER_NATIVE_HISTORY',
        observed_at=history.observed_at,overnight_bridge=covered_from>at)
