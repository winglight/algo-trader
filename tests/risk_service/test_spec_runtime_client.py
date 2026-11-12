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
