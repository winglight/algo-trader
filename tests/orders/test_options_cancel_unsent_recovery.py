from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_group_service import OptionGroupService


def service(*, expired=True, environment='PAPER', found=False):
    target=N(environment=environment)
    command=N(order_group=N(order_group_id='group',action='OPEN',execution_target=target),
        expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=-1 if expired else 60)))
    details=N(entry_authorization=N(command=command))
    result=N()
    runner=N(submit_option_group=AsyncMock(return_value=result) if found else AsyncMock(
        side_effect=OptionDomainError('OPTION_DISPATCH_NOT_FOUND','Exact native attempt is absent.')))
    current=N(sessions=None,details=AsyncMock(return_value={'order_group':{'protection_session_id':'session'}}))
    source=OptionGroupService(current,guard=N(guard=AsyncMock()),risk=N(get=AsyncMock(return_value=details)),runner=runner)
    source.cancels=N(request=AsyncMock(side_effect=OptionDomainError('CANCEL_NATIVE_ORDER_UNRESOLVED','No native parent.')))
    source.dispatches=N(expire_not_started=AsyncMock(return_value=True),finish=AsyncMock())
    return source,command,N(context=target),result


@pytest.mark.asyncio
async def test_expired_unsent_opening_is_recovered_read_only_before_refreshing_cancel_cas():
    source,command,request,_=service()
    with pytest.raises(OptionDomainError,match='VERSION_CONFLICT'):
        await source.cancel('group',request,issuer='risk')
    source.runner.submit_option_group.assert_awaited_once_with(command,recover=True)
    source.dispatches.expire_not_started.assert_awaited_once_with(command)
    source.dispatches.finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_native_receipt_never_uses_the_local_unsent_path():
    source,command,request,receipt=service(found=True)
    with pytest.raises(OptionDomainError,match='VERSION_CONFLICT'):
        await source.cancel('group',request,issuer='risk')
    source.dispatches.finish.assert_awaited_once_with(command,receipt)
    source.dispatches.expire_not_started.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('kwargs',[{'expired':False},{'environment':'LIVE'}])
async def test_unexpired_or_live_cancel_does_not_enter_paper_absence_recovery(kwargs):
    source,_,request,_=service(**kwargs)
    with pytest.raises(OptionDomainError,match='CANCEL_NATIVE_ORDER_UNRESOLVED'):
        await source.cancel('group',request,issuer='risk')
    source.runner.submit_option_group.assert_not_awaited()
    source.dispatches.expire_not_started.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_transport_failure_never_proves_no_order_or_releases_a_send():
    source,_,request,_=service()
    source.runner.submit_option_group.side_effect=OptionDomainError('BROKER_CONNECTION_UNAVAILABLE','No receipt read.')
    with pytest.raises(OptionDomainError,match='BROKER_CONNECTION_UNAVAILABLE'):
        await source.cancel('group',request,issuer='risk')
    source.dispatches.expire_not_started.assert_not_awaited()
