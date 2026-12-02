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


@pytest.mark.asyncio
@pytest.mark.parametrize('cached,slow', [(True,True),(False,True),(True,False)])
async def test_authority_server_timing_separates_db_and_projection_on_hits_and_misses(monkeypatch, caplog, cached, slow):
    from src.risk_service import options_protection
    repository, row, original, target, _ = fixture()
    repository.sessions = sessions
    if cached:
        await repository._read(None, 'session', target)
    thin = {key:value for key,value in row.items() if key!='payload'}
    thin['wire_hash'] = sha256(row['payload'].encode()).hexdigest()
    repository.exposure._row = AsyncMock(side_effect=[thin] if cached else [thin,row])
    times = iter(100 + i * (.125 if slow else .01) for i in range(10))
    monkeypatch.setattr(options_protection, 'perf_counter', lambda: next(times))
    read_id = '88c4b37338ce4b54aaf41f45f13291c0' if cached else 'untrusted-secret'
    result = await repository.close_authority('session',target,read_id=read_id)
    assert result == close_authority_projection(original)
    assert repository.exposure._row.await_count == (1 if cached else 2)
    msgs = [r.getMessage() for r in caplog.records if 'close authority server timing' in r.getMessage()]
    assert len(msgs) == int(slow)
    if slow:
        msg = msgs[0]
        assert ('read='+read_id if cached else 'read=-') in msg and 'untrusted-secret' not in msg
        assert ('cache=hit' if cached else 'cache=miss') in msg
        assert 'metadata_db_ms=125' in msg and 'projection_ms=125' in msg
        assert ('fallback_db_ms=0 fallback_verify_ms=0' if cached else 'fallback_db_ms=125 fallback_verify_ms=125') in msg


@pytest.mark.asyncio
async def test_authenticated_http_client_and_risk_log_the_same_slow_read(monkeypatch, caplog):
    import httpx
    from fastapi import FastAPI
    from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
    from src.orders import options_risk_client
    from src.risk_service import options_protection
    from src.risk_service.routes import options_protection as route
    repository, row, original, target, _ = fixture()
    await repository._read(None,'session',target)
    repository.sessions = sessions
    repository.exposure._row = AsyncMock(return_value={**row,'wire_hash': row['payload_hash']})
    app = FastAPI()
    token = 'local-fixture-only-'*2
    app.state.options_service_auth = OptionServiceAuth({'orders':token})
    app.state.option_protection_repository = repository
    app.include_router(route.router)
    for module in (options_risk_client, options_protection, route):
        times = iter(100 + i*.125 for i in range(10))
        monkeypatch.setattr(module, 'perf_counter', lambda clock=times: next(clock))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://risk') as http:
        client = options_risk_client.OptionRiskClient('http://risk',service_token=token,client=http)
        assert await client.close_authority('session',target) == close_authority_projection(original)
    msgs = [r.getMessage() for r in caplog.records if 'authority' in r.getMessage() and 'timing read=' in r.getMessage()]
    assert len(msgs) == 2
    assert msgs[0].split('read=')[1].split()[:2] == msgs[1].split('read=')[1].split()[:2]
    assert 'server_handler_ms=125.0' in msgs[1]
    assert all(token not in msg for msg in msgs)
