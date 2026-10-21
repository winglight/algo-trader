"""A canceled no-send round must retain the actual Risk closure, not invent it."""
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.unsent_retirement import retain_closed_protection


def case():
    proof=N(original=N(order_group=N(protection_session_id='original-session')),
        model_dump=lambda **kw: {'proof':'original'})
    receipt={'session':{'status':'CLOSED'},'never_sent_cancellation':{'proof':'original'}}
    details=N(session=N(status='CLOSED',actual_legs=[N(signed_contracts=0)]),
        never_sent_cancellation=proof,model_dump=lambda **kw: deepcopy(receipt))
    service=N(protection=N(get=AsyncMock(return_value=details)))
    current={'preparation':{'original':'unchanged'},'protection':{'session':{'status':'RECOVERING'}}}
    return service,current,N(context='original-target'),proof


@pytest.mark.asyncio
async def test_projects_independently_closed_risk_receipt_and_preserves_original_preparation():
    service,current,entry,proof=case()
    assert await retain_closed_protection(service,current,entry,proof)
    service.protection.get.assert_awaited_once_with('original-session','original-target')
    assert current['protection']['session']['status']=='CLOSED'
    assert current['preparation']=={'original':'unchanged'}
    assert not await retain_closed_protection(service,current,entry,proof)
    assert service.protection.get.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['unclosed','wrong-proof','exposure'])
async def test_refuses_unverified_closure_without_mutating_retained_projection(change):
    service,current,entry,proof=case();before=deepcopy(current)
    details=service.protection.get.return_value
    if change=='unclosed':details.session.status='RECOVERING'
    elif change=='wrong-proof':details.never_sent_cancellation=None
    else:details.session.actual_legs[0].signed_contracts=1
    with pytest.raises(OptionDomainError,match='UNSENT_RETIREMENT_UNCONFIRMED'):
        await retain_closed_protection(service,current,entry,proof)
    assert current==before
