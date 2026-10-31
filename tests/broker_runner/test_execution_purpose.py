from types import SimpleNamespace as N
import pytest
from src.broker_runner.execution_purpose import verify_execution_purpose
from ati_shared_sdk.common.broker.errors import BrokerError

@pytest.mark.parametrize('environment,purpose,allowed',[
    ('LIVE','LEDGER_TRADING',True),('PAPER','LEDGER_TRADING',True),('SIMULATED','LEDGER_TRADING',False),
    ('PAPER','ML_VALIDATION',True),('LIVE','ML_VALIDATION',False),('SIMULATED','ML_VALIDATION',False),
    ('PAPER','VALIDATION',True),('LIVE','VALIDATION',False),('SIMULATED','VALIDATION',True),
    ('LIVE','caller-selected-route',False)])
def test_native_writer_enforces_business_authority(environment,purpose,allowed):
    active=N(manifest=lambda:N(environment=environment))
    if allowed:verify_execution_purpose(active,purpose)
    else:
        with pytest.raises(BrokerError):verify_execution_purpose(active,purpose)


@pytest.mark.asyncio
async def test_guarded_stock_resolves_native_adapter_when_business_command_omits_it():
    from datetime import datetime,timedelta,timezone
    from unittest.mock import AsyncMock
    from algo_trader_broker_sdk import OrderResult
    from ati_shared_sdk.common.options.canonical import utc_string
    from ati_shared_sdk.common.options.guarded_dispatch import DispatchAuthorization
    from src.broker_runner.stock_dispatch import GuardedStockDispatch
    from tests.orders.test_adapter_dispatch_identity import command
    now=datetime.now(timezone.utc)
    request=command(None)
    request=request.model_copy(update={'intent':request.intent.model_copy(update={'expires_at':utc_string(now+timedelta(seconds=2))})})
    active=N(manifest=lambda:N(adapter_id='runner-native'))
    async def native(scope,stock,*,authorize,check_authority):
        await authorize()
        check_authority()
        return OrderResult(adapter_id='runner-native',adapter_order_id='native-1',status='Submitted',
            filled=0,remaining=1,avg_fill_price=None,contract={})
    context=N(guard=AsyncMock(return_value=(active,None)),guarded_stock_order=AsyncMock(side_effect=native))
    repository=N(receipt=AsyncMock(return_value=None),begin_send=AsyncMock(return_value=now),finish=AsyncMock())
    def proof(authority):
        return N(authorize=AsyncMock(return_value=DispatchAuthorization(authority=authority,
            request_hash=request.request_hash,checked_at=utc_string(now),valid_until=utc_string(now+timedelta(seconds=1)))))
    service=GuardedStockDispatch(repository,context,orders=proof('ORDERS'),risk=proof('RISK'),clock=lambda:now)
    result=await service.submit(request)
    assert result.adapter_id=='runner-native'
    repository.begin_send.assert_awaited_once()
    context.guarded_stock_order.assert_awaited_once()
