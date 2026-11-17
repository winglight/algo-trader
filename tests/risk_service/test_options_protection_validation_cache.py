from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget, ProtectionSession
from ati_shared_sdk.common.options.protection import ProtectionDetails
from src.risk_service.options_protection import OptionProtectionRepository
from tests.orders.test_options_groups_mariadb import inputs


def fixture():
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='synthetic', profile_id='fixture', expected_generation=1)
    spec, _ = inputs(target)
    now = datetime.now(timezone.utc)
    details = ProtectionDetails(spec=spec, session=ProtectionSession(
        protection_session_id='session', round_id='round', plan_hash=content_hash('OptionExecutionSpec', spec.model_dump(mode='json')),
        execution_target=target, status='PREPARED', actual_legs=[], effective_stop_value='1', highwater_value=None,
        guardian_owner='guardian', guardian_epoch=1, lease_expires_at=utc_string(now+timedelta(seconds=15)),
        active_close_group_id=None, orders_checkpoint='orders', account_checkpoint='account', resource_version=1),
        reservation_id=None, health_reasons=[], active_close_intent_id=None, close_reason=None, requested_groups=None)
    payload = details.model_dump(mode='json')
    row = dict(payload=canonical_bytes(payload).decode(), payload_hash=digest(payload), account_key=account_key(target),
        round_id='round', resource_version=1, status='PREPARED', session_id='session')
    exposure = N(sessions=None, _row=AsyncMock(return_value=row))
    return OptionProtectionRepository(exposure), row, details, target, now


@pytest.mark.asyncio
async def test_identical_bytes_reuse_validation_but_not_database_read_or_current_writer_checks():
    repository, row, original, target, now = fixture()
    with patch.object(ProtectionDetails, 'model_validate', wraps=ProtectionDetails.model_validate) as validate:
        first = await repository._read(None, 'session', target)
        first.health_reasons.append('CALLER_MUTATION')
        second = await repository._read(None, 'session', target)
        assert validate.call_count == 1
        assert repository.exposure._row.await_count == 2
        assert second == original and second is not first
        repository._now = AsyncMock(return_value=now+timedelta(seconds=16))
        with pytest.raises(OptionDomainError, match='WRITER_FENCED'):
            await repository._writer(None, second, 'guardian', 1)
        row['resource_version'] = 2
        with pytest.raises(OptionDomainError, match='PROTECTION_STATE_CONFLICT'):
            await repository._read(None, 'session', target)


@pytest.mark.asyncio
async def test_changed_bytes_cannot_reuse_a_hash_or_hide_changed_scope():
    repository, row, original, target, _ = fixture()
    await repository._read(None, 'session', target)
    payload = original.model_dump(mode='json')
    payload['health_reasons'] = ['CHANGED']
    row['payload'] = canonical_bytes(payload).decode()
    with pytest.raises(OptionDomainError, match='PROTECTION_STATE_CONFLICT'):
        await repository._read(None, 'session', target)
    row['payload_hash'] = digest(payload)
    assert (await repository._read(None, 'session', target)).health_reasons == ['CHANGED']
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await repository._read(None, 'session', target.model_copy(update={'account_id': 'different'}))


@pytest.mark.asyncio
async def test_uncommitted_cached_write_cannot_replace_database_state():
    repository, row, original, target, _ = fixture()
    changed = repository._change(original, health_reasons=['NEW'])
    wire = changed.model_dump(mode='json')
    repository._remember('session', digest(wire), canonical_bytes(wire).decode(), changed)
    assert await repository._read(None, 'session', target) == original
    assert changed.session.resource_version == 2 and original.session.resource_version == 1
    with pytest.raises((ValidationError, OptionDomainError)):
        repository._change(original, session={'status': 'INVALID'})


def test_validation_cache_has_a_fixed_bound():
    repository, row, original, _, _ = fixture()
    for i in range(40):
        repository._remember(str(i), row['payload_hash'], row['payload'], original)
    assert len(repository._validated) == 32
