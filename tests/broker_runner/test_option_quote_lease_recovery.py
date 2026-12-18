from types import SimpleNamespace as N
from unittest.mock import AsyncMock,Mock
import pytest
from algo_trader_broker_sdk.options import OptionQuote, OptionScope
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


@pytest.mark.asyncio
async def test_each_quote_is_guarded_once_before_publish_and_scope_changes_end_the_lease(setup, monkeypatch):
    runtime, parsed, manager = setup
    scope = OptionScope(protocol_version='options/1.0', execution_target='b'*64, profile_id='profile',
                        account='account', environment='paper', expected_generation=1)
    cid = 'opt_' + 'a'*64
    stamp = '2026-12-05T11:30:00Z'
    raw = OptionQuote(cid, None, None, None, None, stamp, stamp, 'IBKR', 'IBKR_LIVE', 'MISSING',
        scope.account, None, None, None, None, None, None, None, 0, None, oi_observed_at=stamp)
    closed = False

    async def native_quotes(request):
        nonlocal closed
        try:
            yield raw
            # A packet already queued on the old adapter cannot cross a
            # connection generation change.
            runtime._nonce += 1
            yield raw
        finally:
            closed = True

    active = N(adapter_id='ibkr-paper', bind_option_account=Mock(), stream_option_quotes=native_quotes)
    parsed.bindings = (N(adapter_id=active.adapter_id, canonical_id=cid),)
    parsed.feed, parsed.lease_seconds = 'IBKR_LIVE', 30
    parsed.purpose = 'RESEARCH'
    runtime._nonce = 1
    runtime.current_account = AsyncMock(return_value=(active, 'verified'))
    runtime.guard.return_value = (active, 'verified')
    manager.start_stream = AsyncMock(return_value=object())
    monkeypatch.setattr(routes, 'scope_of', lambda *_: scope)
    monkeypatch.setattr(routes, '_lease', lambda *args: None)

    await routes.subscribe(object())
    stream = manager.start_stream.await_args.args[1]
    assert (await anext(stream)).quote == raw
    runtime.guard.assert_awaited_once_with(scope)
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await anext(stream)
    assert runtime.guard.await_count == 2 and closed
