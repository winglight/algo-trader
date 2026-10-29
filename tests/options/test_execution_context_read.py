import asyncio
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.service import LocalOptionsService


@pytest.mark.parametrize('changes', [
    {}, {'expected_generation':24}, {'profile_id':'reconnected'},
    {'account_id':'another-account'}, {'broker':'IBKR'}, {'environment':'LIVE'},
])
def test_current_binding_observation_never_invalidates_an_economic_plan(changes):
    async def run():
        old=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='account',profile_id='alpaca_paper',expected_generation=23)
        target=old.model_copy(update=changes)
        current=dict(execution_target=old.model_dump(mode='json'),plan=dict(spec=dict(protocol='option-plan/1.0',groups=1),content_hash='economic-plan-hash'))
        frozen=deepcopy(current['plan'])
        service=LocalOptionsService(N(read=AsyncMock(return_value=current),sessions=None),risk=None,orders=None,
            guard=N(current=AsyncMock(return_value=target),guard=AsyncMock()))
        result=await service.read('basket','owner')
        assert result['execution_context_changed'] is False
        assert result['execution_connection_changed'] is False
        assert result['plan']==frozen
        assert result['analysis_execution_target']==target.model_dump(mode='json')
        assert result['execution_target']==old.model_dump(mode='json')
        assert result['current_binding_unavailable'] is False
    asyncio.run(run())
