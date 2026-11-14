"""BUG-678: deterministic concurrency, responsiveness and read-contract regressions."""
import asyncio
import logging
import threading
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi import HTTPException

from ati_shared_sdk.common.schemas import StrategyPackageBundle
from src.strategy_spec_service import api
from src.strategy_spec_service.schemas import StrategySpecPerformanceDetailResponse, StrategySpecRuntimeLogGroupsResponse
from src.strategy_spec_service.service import StrategySpecService
from tests.strategy_spec_service.test_invalid_stored_bundle_read_views import _InvalidBundleRepository


@pytest.fixture(autouse=True)
def service_lookup(monkeypatch):
    monkeypatch.setattr(api, "_get_service", lambda request: request.app.state.strategy_spec_service)


def _app(service):
    app = FastAPI()
    app.state.strategy_spec_service = service
    app.include_router(api.router)
    @app.get('/healthz')
    async def health():
        return {'ok': True}
    return app


def _fake_service():
    return SimpleNamespace(
        get_deployment=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {'deploymentId': 7})),
        get_runtime_log_groups=AsyncMock(return_value=StrategySpecRuntimeLogGroupsResponse()),
        get_deployment_performance=AsyncMock(return_value=StrategySpecPerformanceDetailResponse(scope='deployment', deploymentId=7)),
    )


def test_overview_independent_reads_overlap_without_dropping_response_fields():
    async def run():
        service = _fake_service()
        logs_started, performance_started = asyncio.Event(), asyncio.Event()
        async def logs(*args, **kwargs):
            logs_started.set()
            await asyncio.wait_for(performance_started.wait(), 1)
            return StrategySpecRuntimeLogGroupsResponse()
        async def performance(*args, **kwargs):
            performance_started.set()
            await asyncio.wait_for(logs_started.wait(), 1)
            return StrategySpecPerformanceDetailResponse(scope='deployment', deploymentId=7, netPnl=123)
        service.get_runtime_log_groups.side_effect = logs
        service.get_deployment_performance.side_effect = performance
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(service)), base_url='http://test') as client:
            response = await client.get('/spec/deployments/7/view?section=overview')
        assert response.status_code == 200
        assert set(response.json()) == {'deployment', 'runtimeLogGroups', 'performance'}
        assert response.json()['performance']['netPnl'] == 123
    asyncio.run(run())


@pytest.mark.parametrize('status,detail', [
    (409, {'code': 'ACCOUNT_SCOPE_CHANGED', 'reason': 'LEDGER_SCOPE_CHANGED'}),
    (409, {'code': 'DAILY_METRICS_NOT_READY'}),
    (409, 'ACCOUNT_SCOPE_CHANGED: LEDGER_SCOPE_CHANGED'),
    (503, 'Orders performance service unavailable'),
])
def test_overview_keeps_runtime_readable_when_performance_is_unavailable(status, detail):
    async def run():
        service = _fake_service()
        service.get_deployment_performance.side_effect = HTTPException(status, detail)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(service)), base_url='http://test') as client:
            response = await client.get('/spec/deployments/7/view?section=overview')
            strict = await client.get('/spec/deployments/7/view?section=performance')
        assert response.status_code == 200
        assert response.json()['deployment'] == {'deploymentId': 7}
        assert 'runtimeLogGroups' in response.json()
        assert 'performance' not in response.json()  # no zero or old account ledger
        assert response.json()['performanceError'] == {'status': status, 'detail': detail}
        assert strict.status_code == status
        assert strict.json()['detail'] == detail
    asyncio.run(run())


def test_overview_does_not_hide_permission_or_unrecognized_performance_errors():
    async def run():
        for status, detail in [(403, 'Forbidden'), (409, {'code': 'OTHER_CONFLICT'}), (500, 'Internal error')]:
            service = _fake_service()
            service.get_deployment_performance.side_effect = HTTPException(status, detail)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(service)), base_url='http://test') as client:
                response = await client.get('/spec/deployments/7/view?section=overview')
            assert response.status_code == status
    asyncio.run(run())


@pytest.mark.parametrize('cancel_request', [False, True])
def test_overview_cancels_and_joins_sibling_work(cancel_request):
    async def run():
        service = _fake_service()
        started, finished = asyncio.Event(), asyncio.Event()
        async def logs(*args, **kwargs):
            await started.wait()
            if not cancel_request:
                raise RuntimeError('upstream read failed')
            await asyncio.Event().wait()
        async def performance(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
        service.get_runtime_log_groups.side_effect = logs
        service.get_deployment_performance.side_effect = performance
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(service)), base_url='http://test') as client:
            task = asyncio.create_task(client.get('/spec/deployments/7/view?section=overview'))
            if cancel_request:
                await started.wait()
                task.cancel()
            with pytest.raises(asyncio.CancelledError if cancel_request else RuntimeError):
                await task
            assert finished.is_set()
    asyncio.run(run())


@pytest.mark.parametrize('valid', [False, True])
def test_configuration_reads_bundle_once_and_matches_existing_projection(valid):
    async def run():
        repo = _InvalidBundleRepository()
        if valid:
            repo.payload['normalizedSpec'] = {'metadata': {'workflowId': 'valid', 'name': 'Valid'}}
        original_payload = deepcopy(repo.payload)
        original_get = repo.get_version_bundle_payload
        repo.get_version_bundle_payload = AsyncMock(side_effect=original_get)
        repo.get_version_bundle = AsyncMock(side_effect=AssertionError('must not fetch and validate twice'))
        service = StrategySpecService(repository=repo)
        result = await service.get_deployment_configuration_view(15)
        assert set(result) == {'deployment', 'riskEESummary', 'bundle'}
        assert result['riskEESummary']['validation']['ok'] is False
        assert result['riskEESummary']['supportsHotReload'] is False
        assert result['bundle']['normalizedSpec']['metadata']['name'] == ('Valid' if valid else 'Legacy')
        repo.get_version_bundle_payload.assert_awaited_once_with(48)
        assert repo.payload == original_payload
    asyncio.run(run())


def test_configuration_projection_does_not_block_health_or_mutate_shared_state(monkeypatch):
    async def run():
        repo = _InvalidBundleRepository()
        service = StrategySpecService(repository=repo)
        entered, release = threading.Event(), threading.Event()
        loop_thread = threading.get_ident()
        def projection(deployment, raw):
            assert threading.get_ident() != loop_thread
            entered.set()
            assert release.wait(2)
            return {'deployment': {'deploymentId': 15}, 'bundle': {}, 'riskEESummary': {}}
        monkeypatch.setattr(service, '_project_deployment_configuration_view', projection)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(service)), base_url='http://test') as client:
            task = asyncio.create_task(client.get('/spec/deployments/15/view?section=configuration'))
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                response = await asyncio.wait_for(client.get('/healthz'), .5)
                assert response.json() == {'status': 'ok'}
            finally:
                release.set()
            assert (await task).status_code == 200
    asyncio.run(run())


def test_compact_projection_selects_before_serialization_and_preserves_defaults(monkeypatch):
    repo = _InvalidBundleRepository()
    repo.payload['normalizedSpec'] = {'metadata': {'workflowId': 'valid', 'name': 'Valid'}}
    repo.payload['manifest']['deploymentDefaults'] = {'quantity': 1}
    repo.payload['manifest']['runtimeOverrideDefaults'] = {'example': True}
    repo.payload['compiledSpec'] = {'deploymentDefaults': {'quantity': 1}, 'largeGraph': ['unused'] * 1000}
    bundle = StrategyPackageBundle.model_validate(repo.payload)
    original = type(bundle.normalized_spec).model_dump
    seen = []
    def dump(self, **kwargs):
        seen.append(kwargs.get('include'))
        return original(self, **kwargs)
    monkeypatch.setattr(type(bundle.normalized_spec), 'model_dump', dump)
    result = StrategySpecService()._build_deployment_detail_bundle(bundle).model_dump(by_alias=True, mode='json')
    assert seen == [{'api_version', 'kind', 'metadata', 'spec_hash'}]
    assert result['manifest']['deploymentDefaults'] == {'quantity': 1}
    assert result['manifest']['runtimeOverrideDefaults'] == {'example': True}
    assert result['compiledSpec'] == {'deploymentDefaults': {'quantity': 1}}
    assert result['normalizedSpec']['metadata']['name'] == 'Valid'


def test_stage_timings_do_not_log_payloads(caplog):
    async def run():
        with caplog.at_level(logging.INFO):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(_fake_service())), base_url='http://test') as client:
                assert (await client.get('/spec/deployments/7/view?section=overview')).status_code == 200
        rows = [r for r in caplog.records if r.message == 'strategy_spec.deployment_view.stage']
        assert {r.stage for r in rows} == {'deployment', 'runtime_logs', 'performance'}
        assert all(r.elapsed_ms >= 0 and r.outcome == 'ok' for r in rows)
        assert all('payload' not in r.__dict__ for r in rows)
    asyncio.run(run())


@pytest.mark.parametrize('missing', ['deployment', 'version'])
def test_missing_configuration_is_still_404(missing):
    async def run():
        repo = _InvalidBundleRepository()
        if missing == 'deployment':
            repo.get_deployment = AsyncMock(return_value=None)
        else:
            repo.get_version_bundle_payload = AsyncMock(return_value=None)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(StrategySpecService(repository=repo))), base_url='http://test') as client:
            assert (await client.get('/spec/deployments/15/view?section=configuration')).status_code == 404
    asyncio.run(run())


def test_executable_configuration_full_response_equivalence_and_concurrent_isolation():
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    from src.strategy_spec_service.schemas import StrategySpecDeploymentSummary

    async def run():
        repo = _InvalidBundleRepository()
        ee = compile_strategy_v3_exit({
            'schemaVersion': 'strategy-exit-lifecycle.v3',
            'rules': [{'ruleId': 'initial', 'semantic': 'hard_stop.fixed_points',
                       'layer': 'risk', 'enabled': True,
                       'triggerParams': {'mode': 'fixed_points', 'value': 10}}],
        }, timeframe='1m')
        repo.payload['normalizedSpec'] = {
            'metadata': {'workflowId': 'valid-with-ee', 'name': 'Valid'},
            'exitEngineSpec': ee.model_dump(by_alias=True, mode='json'),
        }
        service = StrategySpecService(repository=repo)
        # Same reference composition as the pre-optimization implementation.
        deployment = await repo.get_deployment(15)
        bundle = await repo.get_version_bundle(48)
        expected = {
            'deployment': StrategySpecDeploymentSummary.model_validate(deployment).model_dump(by_alias=True, mode='json'),
            'riskEESummary': service._build_effective_risk_ee_summary(deployment, bundle).model_dump(by_alias=True, mode='json'),
            'bundle': service._build_deployment_detail_bundle(bundle).model_dump(by_alias=True, mode='json'),
        }
        assert expected['riskEESummary']['validation']['ok'] is True
        assert expected['riskEESummary']['supportsHotReload'] is True
        results = await asyncio.gather(*(service.get_deployment_configuration_view(15) for _ in range(8)))
        assert all(result == expected for result in results)
        results[0]['bundle']['normalizedSpec']['metadata']['name'] = 'modified consumer'
        assert results[1] == expected
        assert await service.get_deployment_configuration_view(15) == expected
    asyncio.run(run())
