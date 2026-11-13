import asyncio,json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.market import OptionMarketQuery
from src.account.options_projection import RunnerAccountEvidence
from src.market_data.options_service import OptionMarketService


@pytest.mark.asyncio
@pytest.mark.parametrize('broker',['ALPACA','IBKR'])
async def test_slow_account_capture_does_not_hold_alpaca_quotes_but_ibkr_catalog_is_serialized(monkeypatch,broker):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    target=spec.execution_target.model_copy(update=dict(broker=broker))
    lock=asyncio.Lock();account_started=asyncio.Event();release=asyncio.Event();quoted=asyncio.Event()
    @asynccontextmanager
    async def catalog(*args,**kwargs):
        async with lock:yield
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock',catalog)
    async def account(*args):
        account_started.set();await release.wait()
        raise RuntimeError('capture complete')
    async def quote(query):quoted.set();return 'native quote'
    reader=RunnerAccountEvidence(N(option_account_state=AsyncMock(side_effect=account),
        option_recovery_context=AsyncMock(return_value=None)))
    market=OptionMarketService(None);market._snapshot=quote
    first=asyncio.create_task(reader.option_account_observation(target));await asyncio.wait_for(account_started.wait(),1)
    second=asyncio.create_task(market.snapshot(OptionMarketQuery(context=target,legs=spec.legs,bindings=[b.model_copy(update=dict(broker=broker)) for b in spec.bindings],purpose='ENTRY',max_age_ms=3000,max_leg_skew_ms=1000)))
    try:
        if broker=='ALPACA':
            assert await asyncio.wait_for(asyncio.shield(second),1)=='native quote'
            assert not first.done()
        else:
            await asyncio.sleep(.01)
            assert not quoted.is_set()
    finally:
        release.set()
        results=await asyncio.gather(first,second,return_exceptions=True)
    assert isinstance(results[0],RuntimeError) and results[1]=='native quote'
