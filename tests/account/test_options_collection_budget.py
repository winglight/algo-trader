"""Complete broker reads must not expire local ownership before collection ends."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import asyncio

import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import BrokerAccountObservation
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from src.account.options_service import OptionAccountEvidenceService


@pytest.mark.asyncio
@pytest.mark.parametrize('mode, expected_reads', [('recover', 2), ('offline', 2), ('service_unavailable', 1)])
async def test_account_retries_only_the_ownership_read_after_transport_loss(monkeypatch, mode, expected_reads):
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='account',
        profile_id='profile', expected_generation=1)
    observation = N(execution_target=target)
    capabilities = N(execution_target=target)
    ownership = N(execution_target=target)
    paths = []

    def respond(request):
        paths.append((request.method, request.url.path))
        assert request.url.params['expected_generation'] == '1'
        if mode == 'service_unavailable':
            return httpx.Response(503, json={'error': {
                'code': 'ORDERS_CONTROL_TRANSPORT_UNAVAILABLE', 'message': 'Downstream unavailable',
            }})
        if len(paths) == 1 or mode == 'offline':
            raise httpx.RemoteProtocolError('connection dropped')
        return httpx.Response(200, json={})

    monkeypatch.setattr('ati_shared_sdk.common.options.orders_client.OrdersOwnershipEvidence',
        N(model_validate=lambda _: ownership))
    repository = N(record=AsyncMock(return_value={'checkpoint': 'original'}),
        latest=AsyncMock(return_value={'complete': True}))
    broker = N(guard_target=AsyncMock(), option_account_capabilities=AsyncMock(return_value=capabilities),
        option_account_observation=AsyncMock(return_value=observation))
    async with httpx.AsyncClient(base_url='http://orders', transport=httpx.MockTransport(respond)) as http:
        orders = OptionOrdersClient('http://orders', service_token='test', client=http)
        service = OptionAccountEvidenceService(repository, broker=broker, orders=orders)
        if mode == 'recover':
            assert await service.snapshot(target, refresh=True, max_age_ms=1000) == {'complete': True}
            repository.record.assert_awaited_once_with(observation, ownership, capabilities)
            repository.latest.assert_awaited_once_with(target, max_age_ms=1000, exact_context=True, checkpoint='original')
        else:
            with pytest.raises(OptionDomainError, match='ORDERS_CONTROL_TRANSPORT_UNAVAILABLE'):
                await service.snapshot(target, refresh=True)
            repository.record.assert_not_awaited()
            repository.latest.assert_not_awaited()

    assert paths == [('GET', '/internal/options/v1/ownership')] * expected_reads
    broker.option_account_observation.assert_awaited_once_with(target)


@pytest.mark.asyncio
async def test_orders_ownership_is_read_during_slow_native_history():
    target = ExecutionTarget(broker="ALPACA", environment="PAPER", account_id="account",
        profile_id="profile", expected_generation=1)
    clock = [datetime.now(timezone.utc)]
    steps = []
    async def observation(value):
        steps.append("native")
        await asyncio.sleep(0.01)
        clock[0] += timedelta(seconds=21)
        return N(execution_target=value, as_of=clock[0])
    async def ownership(value):
        steps.append("ownership")
        return N(execution_target=value, as_of=clock[0])
    async def record(observed, owned, capabilities):
        assert observed.as_of == clock[0] and observed.as_of - owned.as_of == timedelta(seconds=21)
        return {"checkpoint":"original"}
    repo = N(record=AsyncMock(side_effect=record), latest=AsyncMock(return_value={"complete": True}))
    broker = N(guard_target=AsyncMock(), option_account_capabilities=AsyncMock(return_value=N(execution_target=target)),
        option_account_observation=observation)
    service = OptionAccountEvidenceService(repo, broker=broker, orders=N(option_ownership=ownership))
    assert await service.snapshot(target, refresh=True) == {"complete": True}
    assert sorted(steps) == ["native", "ownership"]


def test_account_runner_budget_covers_the_complete_native_read():
    from src.account.application import _build_broker_runner_client_factory
    client = _build_broker_runner_client_factory({}, None, options_service_token="a" * 32)()
    assert client._timeout == 60


@pytest.mark.asyncio
async def test_cold_ownership_projection_refreshes_both_aged_sources_in_parallel():
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='account',
        profile_id='profile', expected_generation=1)
    now = datetime.now(timezone.utc)
    old_ownership = N(execution_target=target, as_of=utc_string(now - timedelta(seconds=7)))
    old_observation = BrokerAccountObservation.model_construct(execution_target=target,
        as_of=utc_string(now - timedelta(seconds=6)))
    new_ownership = N(execution_target=target, as_of=utc_string(now))
    new_observation = BrokerAccountObservation.model_construct(execution_target=target, as_of=utc_string(now))
    capabilities = N(execution_target=target)
    funds_restarted, ownership_restarted = asyncio.Event(), asyncio.Event()

    async def read_funds(_):
        if broker.option_account_observation.await_count == 1:
            return old_observation
        funds_restarted.set()
        await ownership_restarted.wait()
        return new_observation

    async def read_ownership(_):
        if orders.option_ownership.await_count == 1:
            return old_ownership
        ownership_restarted.set()
        await funds_restarted.wait()
        return new_ownership

    repository = N(clock=lambda: now, record=AsyncMock(return_value={'checkpoint': 'fresh'}),
        latest=AsyncMock(return_value={'complete': True}))
    broker = N(guard_target=AsyncMock(), option_account_observation=AsyncMock(side_effect=read_funds),
        option_account_capabilities=AsyncMock(return_value=capabilities))
    orders = N(option_ownership=AsyncMock(side_effect=read_ownership))
    service = OptionAccountEvidenceService(repository, broker=broker, orders=orders)

    assert await asyncio.wait_for(service.snapshot(target, refresh=True), 2) == {'complete': True}
    repository.record.assert_awaited_once_with(new_observation, new_ownership, capabilities)
    repository.latest.assert_awaited_once_with(target, max_age_ms=5000, exact_context=True, checkpoint='fresh')
    assert broker.option_account_observation.await_count == orders.option_ownership.await_count == 2
    broker.option_account_capabilities.assert_awaited_once_with(target)


@pytest.mark.asyncio
async def test_permissions_native_capture_and_ownership_overlap():
    target=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='account',profile_id='profile',expected_generation=1)
    native_started, permissions_started=asyncio.Event(),asyncio.Event()
    steps=[]
    async def observation(value):
        native_started.set()
        await permissions_started.wait()
        steps.append('native-finished')
        return N(execution_target=value)
    async def capabilities(value):
        await native_started.wait()
        permissions_started.set()
        return N(execution_target=value,valid_until=(datetime.now(timezone.utc)+timedelta(seconds=30)).isoformat().replace('+00:00','Z'))
    async def ownership(value):
        assert not steps
        steps.append('ownership')
        return N(execution_target=value)
    repo=N(record=AsyncMock(return_value={"checkpoint":"original"}),latest=AsyncMock(return_value={'complete':True}))
    broker=N(guard_target=AsyncMock(),option_account_observation=observation,option_account_capabilities=capabilities)
    service=OptionAccountEvidenceService(repo,broker=broker,orders=N(option_ownership=ownership))
    assert await asyncio.wait_for(service.snapshot(target,refresh=True),2)=={'complete':True}
    assert steps==['ownership','native-finished']


@pytest.mark.asyncio
@pytest.mark.parametrize('remaining_seconds,refresh_expected', [(9, True), (-1, True), (25, False)])
async def test_near_expiry_permissions_are_refreshed_without_reminting_native_financial_time(remaining_seconds, refresh_expected):
    target=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='account',profile_id='profile',expected_generation=1)
    now=datetime.now(timezone.utc)
    original=N(execution_target=target,valid_until=(now+timedelta(seconds=remaining_seconds)).isoformat().replace('+00:00','Z'))
    fresh=N(execution_target=target,valid_until=(now+timedelta(seconds=30)).isoformat().replace('+00:00','Z'))
    observed=N(execution_target=target,as_of='2026-10-20T20:00:00Z')
    owned=N(execution_target=target)
    repo=N(record=AsyncMock(return_value={"checkpoint":"original"}),latest=AsyncMock(return_value={'complete':True}))
    broker=N(guard_target=AsyncMock(),option_account_observation=AsyncMock(return_value=observed),
        option_account_capabilities=AsyncMock(side_effect=[original,fresh]))
    service=OptionAccountEvidenceService(repo,broker=broker,orders=N(option_ownership=AsyncMock(return_value=owned)))
    await service.snapshot(target,refresh=True)
    assert broker.option_account_capabilities.await_count == (2 if refresh_expected else 1)
    repo.record.assert_awaited_once_with(observed,owned,fresh if refresh_expected else original)
    assert observed.as_of == '2026-10-20T20:00:00Z'
    broker.option_account_observation.assert_awaited_once_with(target)


@pytest.mark.asyncio
async def test_account_waits_for_catalog_before_native_capture_without_reusing_financial_evidence(monkeypatch):
    from contextlib import asynccontextmanager
    from ati_shared_sdk.common.options.account_evidence import account_key
    from src.account.options_projection import RunnerAccountEvidence
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='account',profile_id='profile',expected_generation=1)
    entered,release=asyncio.Event(),asyncio.Event()
    observed=[]
    @asynccontextmanager
    async def catalog(key,profile,generation,*,wait_seconds):
        observed.append((key,profile,generation,wait_seconds));entered.set()
        await release.wait();yield
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock',catalog)
    client=N(option_recovery_context=AsyncMock(return_value=None),
             option_account_state=AsyncMock(side_effect=RuntimeError('Fresh native capture starts here')))
    reader=RunnerAccountEvidence(client)
    task=asyncio.create_task(reader.option_account_observation(target))
    await entered.wait()
    client.option_account_state.assert_not_awaited()
    release.set()
    with pytest.raises(RuntimeError,match='Fresh native capture starts here'):await task
    assert observed==[(account_key(target),'profile',1,30)]
    client.option_account_state.assert_awaited_once_with(reader.scope(target))


@pytest.mark.asyncio
async def test_serial_native_ib_permissions_do_not_age_balances_before_ownership():
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='account',profile_id='profile',expected_generation=1)
    clock=[datetime.now(timezone.utc)]
    native_lock=asyncio.Lock()
    captured=[]
    async def observation(value):
        async with native_lock:
            clock[0]+=timedelta(seconds=1)
            captured.append(N(execution_target=value,as_of=clock[0]))
            await asyncio.sleep(0)
            return captured[-1]
    async def capabilities(value):
        async with native_lock:
            clock[0]+=timedelta(seconds=2)
            await asyncio.sleep(0)
            return N(execution_target=value)
    async def ownership(value):
        clock[0]+=timedelta(seconds=2)
        return N(execution_target=value,as_of=clock[0])
    async def latest(value,**kwargs):
        require((clock[0]-captured[-1].as_of).total_seconds()<=3,
                'ACCOUNT_SNAPSHOT_STALE','Original native balances exceeded the unchanged three-second bound.')
        return {'complete':True}
    repo=N(record=AsyncMock(return_value={"checkpoint":"original"}),latest=latest)
    service=OptionAccountEvidenceService(repo,
        broker=N(guard_target=AsyncMock(),option_account_observation=observation,option_account_capabilities=capabilities),
        orders=N(option_ownership=ownership))
    assert await service.snapshot(target,refresh=True,max_age_ms=3000)=={'complete':True}
    observed,owned,_=repo.record.await_args.args
    assert observed is captured[0]
    assert observed.as_of - owned.as_of == timedelta(seconds=1)
