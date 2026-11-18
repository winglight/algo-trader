from contextlib import asynccontextmanager
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.options_protection import close_authority_projection
from tests.risk_service.test_options_protection_validation_cache import fixture


@asynccontextmanager
async def sessions():
    yield object()


@pytest.mark.asyncio
async def test_current_exact_validated_bytes_need_no_full_payload_read_or_copy():
    repository, row, original, target, _ = fixture()
    await repository._read(None,'session',target)
    repository.sessions = sessions
    thin = {k:v for k,v in row.items() if k!='payload'}
    thin['wire_hash'] = sha256(row['payload'].encode()).hexdigest()
    repository.exposure._row = AsyncMock(return_value=thin)
    repository.get = AsyncMock(side_effect=AssertionError('Already validated exact bytes must use thin current read'))
    actual = await repository.close_authority('session',target)
    assert actual == close_authority_projection(original)
    actual.health_reasons.append('CALLER_MUTATION')
    assert (await repository.close_authority('session',target)).health_reasons == []
    assert repository.exposure._row.await_count == 2
    assert 'SHA2(payload,256)' in repository.exposure._row.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['hash','unknown','columns','scope'])
async def test_thin_read_never_substitutes_changed_or_unknown_source_bytes(case):
    repository, row, original, target, _ = fixture()
    await repository._read(None,'session',target)
    repository.sessions = sessions
    thin = {k:v for k,v in row.items() if k!='payload'}
    thin['wire_hash'] = sha256(row['payload'].encode()).hexdigest()
    if case == 'hash':thin['wire_hash']='0'*64
    if case == 'unknown':thin['payload_hash']=thin['wire_hash']='1'*64
    if case == 'columns':thin['resource_version']+=1
    if case == 'scope':target=target.model_copy(update={'expected_generation':2})
    repository.exposure._row = AsyncMock(return_value=thin)
    repository.get = AsyncMock(side_effect=OptionDomainError('FULL_READ_REQUIRED','Validate actual current bytes'))
    with pytest.raises(OptionDomainError,match='FULL_READ_REQUIRED' if case in {'hash','unknown'} else
        'PROTECTION_STATE_CONFLICT' if case=='columns' else 'EXECUTION_TARGET_CHANGED'):
        await repository.close_authority('session',target)
    assert repository.get.await_count == int(case in {'hash','unknown'})
