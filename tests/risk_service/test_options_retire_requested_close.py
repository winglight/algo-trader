"""A close request is not exposure; native attempts and fills still fence retirement."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.cancel import OptionCancelRequest, OptionUnsentCancellation
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.options_protection import OptionProtectionRepository
from tests.orders.test_options_groups_mariadb import inputs, rehash


@pytest.mark.asyncio
@pytest.mark.parametrize('exposure', [None, 'close_authority', 'close_group', 'fill', 'replacement'])
async def test_native_no_send_proof_can_retire_flat_round_with_user_close_intent(exposure):
    target = ExecutionTarget(account_id='test-account', broker='ALPACA', environment='PAPER',
        profile_id='fixture', expected_generation=1)
    spec, command = inputs(target)
    command = rehash({**command.model_dump(mode='json'),
        'expires_at': utc_string(datetime.now(timezone.utc)-timedelta(seconds=1))})
    proof = OptionUnsentCancellation(request=OptionCancelRequest(context=target, command_id='cancel',
        expected_version=1, reason='USER'), original=command, issuer='risk',
        guardian_instance_id='guardian', guardian_epoch=1, canceled_at=utc_string(datetime.now(timezone.utc)))
    details = N(session=N(status='RECOVERING', actual_legs=[], active_close_group_id=None),
        active_close_intent_id='user-requested-close', entry_authorization=N(command=command),
        close_authorization=None, replacement_receipt=None, recovery=None, orders_evidence=None,
        reservation_id='reservation', spec=spec)
    if exposure == 'close_authority': details.close_authorization = object()
    if exposure == 'close_group': details.session.active_close_group_id = 'closing'
    if exposure == 'fill': details.session.actual_legs = [N(signed_contracts=1)]
    if exposure == 'replacement': details.replacement_receipt = object()
    @asynccontextmanager
    async def sessions():
        yield object()
    ledger = N(sessions=sessions, _lock=AsyncMock(), release=AsyncMock(), get=AsyncMock(return_value={
        'owner_domain':'OPTIONS', 'owner_id':command.order_group.round_id, 'resource_version':1}))
    repository = OptionProtectionRepository(ledger)
    repository._read = AsyncMock(return_value=details)
    repository._change = lambda current, **changes: changes
    repository._save = AsyncMock(side_effect=lambda session, state, event: state)
    if exposure:
        with pytest.raises(OptionDomainError, match='EXPOSURE_UNRESOLVED'):
            await repository.retire_expired_unsent(proof)
        ledger.release.assert_not_awaited()
    else:
        result = await repository.retire_expired_unsent(proof)
        assert result['session']['status'] == 'CLOSED' and result['active_close_intent_id'] is None
        assert result['never_sent_cancellation'] == proof.model_dump(mode='json')
        ledger.release.assert_awaited_once()
