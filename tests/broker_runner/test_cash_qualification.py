from dataclasses import replace
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from algo_trader_broker_sdk.cash_control import CashStockQualification
from ati_shared_sdk.common.options.cash_exposure import CashQualificationRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.cash_qualification import qualify_cash_stock
from src.broker_runner.options_context import RunnerOptionContext


@pytest.mark.asyncio
@pytest.mark.parametrize('environment',['PAPER','LIVE'])
@pytest.mark.parametrize('change',[None,'provider','symbol','connection'])
async def test_native_stock_qualification_is_provider_neutral_and_scoped(environment,change):
    target=ExecutionTarget(broker='provider-v3',environment=environment,account_id='test',profile_id='test',expected_generation=1)
    request=CashQualificationRequest(context=target,symbol='SPY',exchange='AUTO',currency='USD',limit_price='600')
    result=CashStockQualification('provider-v3','provider-v3:opaque','SPY','USD','1','0.01','a'*64)
    if change=='provider':result=replace(result,provider_id='other',instrument_id='other:opaque')
    if change=='symbol':result=replace(result,symbol='QQQ')
    adapter=N(qualify_cash_stock=AsyncMock(return_value=result),manifest=lambda:N(provider_id=target.broker,environment=environment))
    runtime=N(scope=RunnerOptionContext.scope,verified_account=AsyncMock(return_value=(adapter,object())),
              guard=AsyncMock(return_value=(object() if change=='connection' else adapter,object())))
    if change:
        with pytest.raises(OptionDomainError):await qualify_cash_stock(runtime,request)
    else:
        evidence=await qualify_cash_stock(runtime,request)
        assert evidence.instrument_id=='provider-v3:opaque' and evidence.context==target and evidence.price_step=='0.01'
