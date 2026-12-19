from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from ati_shared_sdk.common.discovery import ServiceInstance
from ati_shared_sdk.shared import ServiceConfigResolver
from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry, build_spec_runtime_record
from src.risk_service.spec_runtime_client import SpecRuntimeClient


def record(identity='fixture-current'):
    return {'workflowId': identity, 'strategyId': identity, 'specHash': identity,
            'metadata': {'symbols': ['QQQ']}}


def resolver(discovery):
    return ServiceConfigResolver('strategy-spec', discovery=discovery,
        metadata_keys=('strategy_spec_base_url', 'rest_base_url', 'api_url', 'url'))


def client(lookup, registry, handler):
    return SpecRuntimeClient(lookup, registry,
        client_factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs))


@pytest.mark.asyncio
async def test_discovered_host_replaces_stale_container_dns_and_is_used_for_reload():
    discovery = SimpleNamespace(get_service=AsyncMock(side_effect=[
        ServiceInstance('strategy-spec', 'http://stale-container.invalid:8114'),
        ServiceInstance('strategy-spec', 'http://fixture-host:8114')]))
    registry, calls = SpecRiskRuntimeRegistry(), []
    def request(req):
        calls.append((req.method, req.url.host, req.url.path))
        if req.url.host == 'stale-container.invalid':
            raise httpx.ConnectError('DNS unavailable', request=req)
        return httpx.Response(200, json={'records': [record()]})
    service = client(resolver(discovery), registry, request)
    assert await service.load('QQQ')
    assert registry.records()[0].workflow_id == 'fixture-current'
    await service.reload()
    assert calls == [('GET', 'stale-container.invalid', '/internal/runtime/risk-ee-spec'),
                     ('GET', 'fixture-host', '/internal/runtime/risk-ee-spec'),
                     ('POST', 'fixture-host', '/internal/runtime/risk-spec/reload')]
    assert discovery.get_service.await_count == 2


@pytest.mark.asyncio
async def test_missing_registered_endpoint_is_unavailable_without_inventing_container_hostname():
    discovery = SimpleNamespace(get_service=AsyncMock(return_value=None))
    calls = []
    service = client(resolver(discovery), SpecRiskRuntimeRegistry(), lambda req: calls.append(req))
    with pytest.raises(RuntimeError, match='endpoint is unavailable'):
        await service.load('QQQ')
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize('replacement', [False, True])
async def test_committed_spec_registration_checks_replacement_while_old_peer_returns_503(replacement):
    stale = ServiceInstance('strategy-spec', 'http://old-fixture:8114')
    new = ServiceInstance('strategy-spec', 'http://new-fixture:8114') if replacement else stale
    discovery = SimpleNamespace(get_service=AsyncMock(side_effect=[stale, new]))
    calls = []

    def request(req):
        calls.append(req.url.host)
        return httpx.Response(503 if req.url.host == 'old-fixture' else 200)

    service = client(resolver(discovery), SpecRiskRuntimeRegistry(), request)
    if replacement:
        await service.reload(fresh_discovery=True)
        assert calls == ['old-fixture', 'new-fixture']
    else:
        with pytest.raises(httpx.HTTPStatusError) as raised:
            await service.reload(fresh_discovery=True)
        assert raised.value.response.status_code == 503
        assert calls == ['old-fixture']
    assert discovery.get_service.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['same-address', 'http-error', 'invalid-record', 'invalid-schema'])
async def test_failed_snapshot_preserves_prior_registry_and_never_presents_it_as_a_fresh_read(mode):
    registry = SpecRiskRuntimeRegistry()
    old = build_spec_runtime_record(record('fixture-retained'))
    registry.register(old)
    discovery = SimpleNamespace(get_service=AsyncMock(return_value=ServiceInstance('strategy-spec','http://fixture-host:8114')))
    calls = []
    def request(req):
        calls.append(req)
        if mode == 'same-address':
            raise httpx.ConnectError('unreachable', request=req)
        if mode == 'http-error':
            return httpx.Response(500)
        if mode == 'invalid-schema':
            return httpx.Response(200, json={'records': [record(), {**record(), 'riskManagementSpec': {'enabled': 'invalid-boolean'}}]})
        return httpx.Response(200, json={'records': [record(), None]})
    service = client(resolver(discovery), registry, request)
    with pytest.raises((httpx.HTTPError, ValueError)):
        await service.load('QQQ')
    assert registry.records() == (old,)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_explicit_url_remains_supported_when_discovery_is_disabled():
    lookup = ServiceConfigResolver('strategy-spec', explicit_base_url='http://configured-host:8114')
    calls = []
    def request(req):
        calls.append(req)
        return httpx.Response(200, json={'records': []})
    registry = SpecRiskRuntimeRegistry()
    assert not await client(lookup, registry, request).load('QQQ')
    assert calls[0].url.host == 'configured-host'


@pytest.mark.asyncio
async def test_native_snapshot_removes_invalid_owner_without_disabling_healthy_owner():
    registry = SpecRiskRuntimeRegistry()
    registry.register(build_spec_runtime_record(record('old')))
    lookup = ServiceConfigResolver('strategy-spec', explicit_base_url='http://configured-host:8114')
    def request(req):
        assert req.url.params['isolate_invalid_deployments'] == 'true'
        return httpx.Response(200, json={'records': [{**record(), 'metadata': {'symbols': ['QQQ'], 'deploymentId': 8}}],
            'unavailableDeployments': [{'deploymentId': 9, 'versionId': 21, 'code': 'risk_ee_spec_invalid'}]})
    service = SpecRuntimeClient(lookup, registry, isolate_invalid_deployments=True,
        client_factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(request), **kwargs))
    assert await service.load('QQQ')
    assert len(registry.records()) == 1
    assert registry.records()[0].metadata['deploymentId'] == 8
    assert registry.resolve_by_strategy_identity(symbol='QQQ', identities=['spec-deployment:9']) is None
    assert service.unavailable_deployments['QQQ'][0]['deploymentId'] == 9


@pytest.mark.asyncio
@pytest.mark.parametrize('records,failed', [([], 9), ([{**record(), 'metadata': {'deploymentId': 9}}], 9)])
async def test_native_snapshot_rejects_false_empty_and_conflicting_owners(records, failed):
    registry = SpecRiskRuntimeRegistry()
    old = build_spec_runtime_record(record('retained'))
    registry.register(old)
    lookup = ServiceConfigResolver('strategy-spec', explicit_base_url='http://configured-host:8114')
    service = SpecRuntimeClient(lookup, registry, isolate_invalid_deployments=True,
        client_factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(lambda req:
            httpx.Response(200, json={'records': records, 'unavailableDeployments': [
                {'deploymentId': failed, 'code': 'risk_ee_spec_invalid'}]})), **kwargs))
    with pytest.raises(ValueError):
        await service.load('QQQ')
    assert registry.records() == (old,)


@pytest.mark.asyncio
async def test_concurrent_reads_share_only_inflight_request_and_cancel_isolated():
    import asyncio
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def request(req):
        calls.append(req)
        entered.set()
        await release.wait()
        return httpx.Response(200, json={'records': [record()]})
    registry = SpecRiskRuntimeRegistry()
    service = client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))),registry,request)
    one = asyncio.create_task(service.load('QQQ'))
    two = asyncio.create_task(service.load('QQQ'))
    await entered.wait()
    one.cancel()
    with pytest.raises(asyncio.CancelledError): await one
    release.set()
    assert await two
    assert len(calls) == 1
    assert await service.load('QQQ')
    assert len(calls) == 2, 'successful reads are never cached'


@pytest.mark.asyncio
async def test_market_reads_reuse_recent_snapshot_but_explicit_reads_and_fills_refresh_it():
    clock, calls = [100.0], []

    def request(req):
        calls.append(req)
        return httpx.Response(200, json={'records': [record(f'owner-{len(calls)}')]})

    registry = SpecRiskRuntimeRegistry()
    lookup = ServiceConfigResolver('strategy-spec', explicit_base_url='http://fixture')
    service = SpecRuntimeClient(lookup, registry, clock=lambda: clock[0],
        client_factory=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(request), **kw))
    assert await service.load('QQQ', reuse_recent=True)
    for _ in range(20):
        assert await service.load('QQQ', reuse_recent=True)
    assert len(calls) == 1
    assert await service.load('QQQ')
    assert registry.records()[0].workflow_id == 'owner-2'
    service.invalidate_market_snapshot('QQQ')
    assert await service.load('QQQ', reuse_recent=True)
    assert registry.records()[0].workflow_id == 'owner-3'
    clock[0] += 6
    assert await service.load('QQQ', reuse_recent=True)
    assert registry.records()[0].workflow_id == 'owner-4'


@pytest.mark.asyncio
async def test_failure_cooldown_is_fail_closed_symbol_scoped_and_recovers_without_timer():
    clock, calls = [100.0], []
    registry = SpecRiskRuntimeRegistry()
    old = build_spec_runtime_record(record('retained'))
    registry.register(old)
    fail = [True]
    def request(req):
        calls.append(req)
        if req.url.params.get('symbol') == 'QQQ' and fail[0]: return httpx.Response(503)
        return httpx.Response(200,json={'records':[]})
    service = SpecRuntimeClient(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))),registry,
        client_factory=lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(request),**kw),clock=lambda:clock[0])
    with pytest.raises(httpx.HTTPStatusError): await service.load('QQQ')
    for _ in range(100):
        with pytest.raises(RuntimeError,match='unavailable'): await service.load('QQQ')
    assert len(calls)==1 and registry.records()==(old,)
    assert await service.load('MES') is False
    assert registry.records()==(old,), 'another symbol must not erase unavailable QQQ'
    clock[0] += 2
    fail[0] = False
    assert await service.load('QQQ') is False
    assert registry.records()==(), 'only fresh explicit empty response permits empty registry'
    assert len(calls)==3


@pytest.mark.asyncio
async def test_reload_invalidates_inflight_snapshot_and_clears_failure_cooldown():
    import asyncio
    entered, release = asyncio.Event(), asyncio.Event()
    calls=[]
    async def request(req):
        calls.append(req)
        if req.method=='GET' and len(calls)==1:
            entered.set();await release.wait()
            return httpx.Response(200,json={'records':[record('old-before-reload')]})
        return httpx.Response(200,json={'records':[record('fresh-after-reload')]})
    registry=SpecRiskRuntimeRegistry()
    service=client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))),registry,request)
    old=asyncio.create_task(service.load('QQQ'));await entered.wait()
    await service.reload();release.set()
    with pytest.raises(RuntimeError,match='invalidated'):await old
    assert registry.records()==()
    assert await service.load('QQQ')
    assert registry.records()[0].workflow_id=='fresh-after-reload'
    service._failed_until['QQQ']=float('inf')
    await service.reload()
    assert await service.load('QQQ')


@pytest.mark.asyncio
async def test_cancelled_all_waiters_does_not_leave_unobserved_failure_or_cache_success():
    import asyncio
    entered, release=asyncio.Event(),asyncio.Event()
    async def request(req):
        entered.set();await release.wait();return httpx.Response(503)
    registry=SpecRiskRuntimeRegistry()
    service=client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))),registry,request)
    task=asyncio.create_task(service.load('QQQ'));await entered.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    release.set()
    for _ in range(4):await asyncio.sleep(0)
    assert not service._loads
    assert registry.records()==()
    with pytest.raises(RuntimeError,match='unavailable'):await service.load('QQQ')


@pytest.mark.asyncio
async def test_concurrent_failure_never_becomes_empty_or_prior_snapshot():
    import asyncio
    gate=asyncio.Event();calls=[]
    registry=SpecRiskRuntimeRegistry();old=build_spec_runtime_record(record('prior'));registry.register(old)
    async def request(req):
        calls.append(req);await gate.wait();return httpx.Response(503)
    service=client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))),registry,request)
    reads=[asyncio.create_task(service.load('QQQ')) for _ in range(50)]
    for _ in range(3):await asyncio.sleep(0)
    gate.set();results=await asyncio.gather(*reads,return_exceptions=True)
    assert all(isinstance(value,httpx.HTTPStatusError) for value in results)
    assert len(calls)==1 and registry.records()==(old,)


@pytest.mark.asyncio
async def test_reload_failure_preserves_failure_cooldown_and_old_reads_cannot_publish():
    import asyncio
    entered,release=asyncio.Event(),asyncio.Event()
    async def request(req):
        if req.method=='POST': return httpx.Response(503)
        entered.set();await release.wait();return httpx.Response(200,json={'records':[record()]})
    registry=SpecRiskRuntimeRegistry()
    service=client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))),registry,request)
    task=asyncio.create_task(service.load('QQQ'));await entered.wait()
    service._failed_until['MES']=float('inf')
    with pytest.raises(httpx.HTTPStatusError):await service.reload()
    release.set()
    with pytest.raises(RuntimeError,match='invalidated'):await task
    assert registry.records()==()
    with pytest.raises(RuntimeError,match='unavailable'):await service.load('MES')


@pytest.mark.asyncio
async def test_invalid_schema_never_changes_registry_or_returns_cached_success():
    registry=SpecRiskRuntimeRegistry();old=build_spec_runtime_record(record('old'));registry.register(old)
    calls=[]
    def request(req):calls.append(req);return httpx.Response(200,json={'records':None})
    service=client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))),registry,request)
    for _ in range(2):
        with pytest.raises(ValueError):await service.load('QQQ')
    assert len(calls)==2 and registry.records()==(old,)


@pytest.mark.asyncio
async def test_reads_during_overlapping_reloads_fail_closed_until_both_finish():
    import asyncio
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    posts, gets = [], []
    async def request(req):
        if req.method == 'POST':
            index = len(posts)
            posts.append(req)
            entered[index].set()
            await release[index].wait()
            return httpx.Response(200)
        gets.append(req)
        return httpx.Response(200, json={'records': [record('after-all-reloads')]})
    registry = SpecRiskRuntimeRegistry()
    service = client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))), registry, request)
    first = asyncio.create_task(service.reload())
    await entered[0].wait()
    second = asyncio.create_task(service.reload())
    await entered[1].wait()
    with pytest.raises(RuntimeError, match='reload in progress'):
        await service.load('QQQ')
    release[0].set()
    await first
    with pytest.raises(RuntimeError, match='reload in progress'):
        await service.load('QQQ')
    assert not gets and not registry.records()
    release[1].set()
    await second
    assert await service.load('QQQ')
    assert len(gets) == 1
    assert registry.records()[0].workflow_id == 'after-all-reloads'


@pytest.mark.asyncio
async def test_cancelled_reload_releases_gate_without_publishing_cached_snapshot():
    import asyncio
    entered = asyncio.Event()
    async def request(req):
        if req.method == 'POST':
            entered.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json={'records': []})
    registry = SpecRiskRuntimeRegistry()
    service = client(SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://fixture'))), registry, request)
    reload = asyncio.create_task(service.reload())
    await entered.wait()
    with pytest.raises(RuntimeError, match='reload in progress'):
        await service.load('QQQ')
    reload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reload
    assert service._reloads_inflight == 0
    assert await service.load('QQQ') is False


@pytest.mark.asyncio
async def test_isolated_snapshot_coalesces_without_losing_owner_diagnostics():
    import asyncio
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def request(req):
        assert req.url.params['isolate_invalid_deployments'] == 'true'
        calls.append(req)
        entered.set()
        await release.wait()
        return httpx.Response(200, json={'records': [{**record(), 'metadata': {'symbols': ['QQQ'], 'deploymentId': 8}}],
            'unavailableDeployments': [{'deploymentId': 9, 'code': 'risk_ee_spec_invalid'}]})
    registry = SpecRiskRuntimeRegistry()
    lookup = ServiceConfigResolver('strategy-spec', explicit_base_url='http://configured-host:8114')
    service = SpecRuntimeClient(lookup, registry, isolate_invalid_deployments=True,
        client_factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(request), **kwargs))
    one = asyncio.create_task(service.load('QQQ'))
    two = asyncio.create_task(service.load('QQQ'))
    await entered.wait()
    release.set()
    assert await asyncio.gather(one, two) == [True, True]
    assert len(calls) == 1
    assert registry.records()[0].metadata['deploymentId'] == 8
    assert service.unavailable_deployments['QQQ'][0]['deploymentId'] == 9


@pytest.mark.asyncio
async def test_committed_spec_registration_bypasses_only_stale_endpoint_cache():
    import asyncio

    from ati_shared_sdk.common.change_signals import RESYNC_TOPIC
    from src.risk_service.spec_replay import run_spec_replay

    discovery = SimpleNamespace(get_service=AsyncMock(return_value=None))
    calls = []
    lookup = resolver(discovery)
    # Make the absence deterministic until a forced refresh, regardless of
    # runtime load where this test is running.
    lookup.endpoint._refresh_interval = 3600
    service = client(lookup, SpecRiskRuntimeRegistry(), lambda req: (
        calls.append((req.method, req.url.host, req.url.path)) or httpx.Response(200)))
    queue = asyncio.Queue()
    outcomes = asyncio.Queue()
    signals = SimpleNamespace(open=AsyncMock(return_value=SimpleNamespace(wait=queue.get)))

    async def replay(_subjects, *, fresh_discovery=False):
        try:
            await service.reload(fresh_discovery=fresh_discovery)
        except RuntimeError:
            outcomes.put_nowait((fresh_discovery, "missing"))
            raise
        else:
            outcomes.put_nowait((fresh_discovery, "ok"))

    worker = asyncio.create_task(run_spec_replay(signals, replay))
    try:
        # Cold start caches absence. A plain resync does not use the event
        # bypass, nor does an unrelated service registry publication.
        assert await asyncio.wait_for(outcomes.get(), 1) == (False, "missing")
        cold_start_lookups = discovery.get_service.await_count
        discovery.get_service.return_value = ServiceInstance("strategy-spec", "http://fixture-host:8114")
        queue.put_nowait([("service.registry", "orders"), (RESYNC_TOPIC, "*")])
        assert await asyncio.wait_for(outcomes.get(), 1) == (False, "missing")
        assert discovery.get_service.await_count == cold_start_lookups
        assert not calls

        # A coalesced resync and committed SPEC registration must not drop
        # the only new evidence or cause two replays.
        queue.put_nowait([(RESYNC_TOPIC, "*"), ("service.registry", "strategy-spec-service")])
        assert await asyncio.wait_for(outcomes.get(), 1) == (True, "ok")
        assert discovery.get_service.await_count == cold_start_lookups + 1
        assert calls == [("POST", "fixture-host", "/internal/runtime/risk-spec/reload")]

        # A later ordinary full resync uses the now valid cached endpoint.
        queue.put_nowait([(RESYNC_TOPIC, "*")])
        assert await asyncio.wait_for(outcomes.get(), 1) == (False, "ok")
        assert discovery.get_service.await_count == cold_start_lookups + 1
        assert len(calls) == 2

        # A committed registration supersedes a positive cache as well.
        queue.put_nowait([("service.registry", "strategy-spec")])
        assert await asyncio.wait_for(outcomes.get(), 1) == (True, "ok")
        assert discovery.get_service.await_count == cold_start_lookups + 2
        assert len(calls) == 3
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_committed_replacement_must_not_acknowledge_reload_on_draining_healthy_peer():
    discovery = SimpleNamespace(get_service=AsyncMock(side_effect=[
        ServiceInstance('strategy-spec', 'http://old-fixture:8114'),
        ServiceInstance('strategy-spec', 'http://new-fixture:8114')]))
    lookup = resolver(discovery)
    lookup.endpoint._refresh_interval = 3600
    await lookup.resolve()
    calls = []
    service = client(lookup, SpecRiskRuntimeRegistry(), lambda req: (
        calls.append(req.url.host) or httpx.Response(200)))
    await service.reload(fresh_discovery=True)
    assert calls == ['new-fixture']
