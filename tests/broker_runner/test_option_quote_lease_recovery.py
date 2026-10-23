from types import SimpleNamespace as N
from unittest.mock import AsyncMock,Mock
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.plan_streams import subscription_transport_failed
from src.broker_runner import options_stream_routes as routes


@pytest.fixture
def setup(monkeypatch):
    scope=object();runtime=N(guard=AsyncMock());parsed=N(subscription_id='lease',owner_id='owner')
    manager=N(stream_metadata=Mock(return_value=dict(kind='option_quotes',scope=scope,owner='owner')),
        heartbeat=Mock(return_value=True),stop_stream=AsyncMock(return_value=True))
    monkeypatch.setattr(routes,'_authorize',lambda *a:runtime)
    monkeypatch.setattr(routes,'_parse',AsyncMock(return_value=parsed))
    monkeypatch.setattr(routes,'_manager',lambda *a:manager)
    monkeypatch.setattr(routes,'scope_of',lambda *a:scope)
    return runtime,parsed,manager


@pytest.mark.asyncio
@pytest.mark.parametrize('missing',[True,False])
async def test_expired_real_lease_is_transport_recovery_not_owner_rejection(setup,missing):
    runtime,_,manager=setup
    if missing:manager.stream_metadata.return_value=None
    else:manager.heartbeat.return_value=False
    with pytest.raises(OptionDomainError,match='OPTION_STREAM_LEASE_LOST') as error:
        await routes._control(object(),'lease',stop=False)
    assert subscription_transport_failed(error.value)
    runtime.guard.assert_awaited_once();manager.stop_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_expired_lease_stop_is_idempotent(setup):
    runtime,_,manager=setup;manager.stream_metadata.return_value=None
    assert await routes._control(object(),'lease',stop=True)==dict(stopped=False)
    runtime.guard.assert_awaited_once();manager.stop_stream.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('mismatch',['owner','scope','identity'])
async def test_real_owner_scope_or_path_mismatch_never_retries(setup,mismatch):
    _,parsed,manager=setup
    if mismatch=='identity':parsed.subscription_id='other'
    else:manager.stream_metadata.return_value[mismatch]='other'
    with pytest.raises(OptionDomainError,match='OPTION_STREAM_OWNER_INVALID') as error:
        await routes._control(object(),'lease',stop=False)
    assert not subscription_transport_failed(error.value)
    manager.heartbeat.assert_not_called();manager.stop_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_lease_cannot_reconnect_a_changed_financial_scope(setup):
    runtime,_,manager=setup;manager.stream_metadata.return_value=None
    runtime.guard.side_effect=OptionDomainError('EXECUTION_TARGET_CHANGED','Changed')
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED') as error:
        await routes._control(object(),'lease',stop=False)
    assert not subscription_transport_failed(error.value)
