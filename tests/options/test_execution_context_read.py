import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.service import LocalOptionsService


@pytest.mark.parametrize('changes,account_changed,connection_changed', [
    ({},False,False),({'expected_generation':24},False,True),
    ({'profile_id':'reconnected'},False,True),({'account_id':'another-account'},True,True),
    ({'broker':'IBKR'},True,True),({'environment':'LIVE'},True,True),
])
def test_connection_restart_is_not_reported_as_account_switch(changes,account_changed,connection_changed):
    async def run():
        old=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='account',profile_id='alpaca_paper',expected_generation=23)
        target=old.model_copy(update=changes)
        current=dict(execution_target=old.model_dump(mode='json'),plan=dict(spec=dict(execution_target=old.model_dump(mode='json'))))
        service=LocalOptionsService(N(read=AsyncMock(return_value=current),sessions=None),risk=None,orders=None,
            guard=N(current=AsyncMock(return_value=target),guard=AsyncMock()))
        result=await service.read('basket','owner')
        assert result['execution_context_changed'] is account_changed
        assert result['execution_connection_changed'] is connection_changed
        assert result['plan']['spec']['execution_target']==old.model_dump(mode='json')
    asyncio.run(run())
