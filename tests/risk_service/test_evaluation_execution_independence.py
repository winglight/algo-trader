"""Order risk uses current financial rules; an adapter label cannot select a different gate."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from src.risk_service.routes.evaluation import _build_global_halt_decision, _resolve_order_account_equity
from src.risk_service.schemas import OrderEvaluationPayload

@pytest.mark.asyncio
@pytest.mark.parametrize('adapter',[None,'retired-paper','caller-live'])
async def test_caller_native_metadata_cannot_change_risk_scope(adapter):
    raw=dict(symbol='MNQ',side='BUY',quantity=1)
    if adapter is not None:raw['adapterId']=adapter
    payload=OrderEvaluationPayload.model_validate(raw)
    runtime=N(describe_halt_status=AsyncMock(return_value={'daily_halt':True,'metrics':{'latest_equity':10000}}),
        bind_adapter=AsyncMock(side_effect=AssertionError('Business requests cannot choose financial scope')))
    request=N(app=N(state=N(global_runtime=runtime)))
    decision=await _build_global_halt_decision(payload,request)
    assert decision is not None
    assert await _resolve_order_account_equity(payload,request)==10000
    runtime.bind_adapter.assert_not_awaited()
    assert 'adapter_id' not in payload.model_dump()
