"""Research keeps native IV observations independently of option BBO availability."""
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import json
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.market_data.model_inputs import read_aligned_quotes


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose,missing_contract,allowed',[('RESEARCH',False,True),('ENTRY',False,False),('RESEARCH',True,False)])
async def test_exact_research_observation_can_retain_iv_without_inventing_quotes(purpose,missing_contract,allowed):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    at='2026-10-05T14:00:00Z'
    market=N(quotes=[] if missing_contract else [N(contract_id=l.contract.contract_id,bid=None,ask=None,iv_decimal='0.25',greeks_as_of=at,as_of=at) for l in spec.legs])
    stock=UnderlyingSnapshot(context=spec.execution_target,underlying='SPY',bid='599.99',ask='600.01',last='600',as_of=at,observed_at=at,
        source=spec.execution_target.broker+':native_stock_market',feed='SIP',price_quality='CURRENT',quote_time_basis='PROVIDER_QUOTE',bid_size='10',ask_size='10')
    service=N(snapshot=AsyncMock(return_value=market),underlying_snapshot=AsyncMock(return_value=stock))
    query=N(context=spec.execution_target,legs=spec.legs,purpose=purpose,market_query=lambda:object(),max_leg_skew_ms=2000)
    if allowed:
        actual,native=await read_aligned_quotes(service,query)
        assert actual is market and native==stock
        assert all(q.bid is None and q.ask is None and q.greeks_as_of==at for q in actual.quotes)
    else:
        with pytest.raises(OptionDomainError,match='QUOTE_MISSING'):await read_aligned_quotes(service,query)
