from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.schemas import StrategySpecDocument
from src.strategy_spec_service.api import router
from src.strategy_spec_service.service import StrategySpecService


def bundle(*, symbol='MNQ', primary=None, universe=None, subscriptions=True):
    spec = StrategySpecDocument.model_validate({
        'metadata': {'workflowId': f'fixture-{symbol}', 'name': 'Clock isolation fixture'},
        'primaryTimeframe': primary,
        'specLayeringMode': 'strategy_v3',
        'dataSubscriptionSpec': {'subscriptions': [
            {'subscriptionId': 'one', 'symbol': symbol, 'stream': 'bars', 'timeframe': '1m'},
            {'subscriptionId': 'five', 'symbol': symbol, 'stream': 'bars', 'timeframe': '5m'},
        ] if subscriptions else []},
        'strategyV3Projection': {
            'riskOverlay': {'schemaVersion': 'strategy-risk-overlay.v3', 'rules': []},
            'exitLifecycle': {'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [{
                'ruleId': 'stop', 'layer': 'risk', 'semantic': 'hard_stop.atr_multiple',
                'enabled': True, 'triggerParams': {'atrPeriod': 14, 'mode': 'atr_multiple', 'unit': 'atr', 'value': 2},
            }]},
        },
    })
    return SimpleNamespace(normalized_spec=spec, manifest=SimpleNamespace(universe_spec=universe or {}))


def service(bad, **extra):
    rows = [dict(deployment_id=9, version_id=21, package_id=1, package_key='bad', status='running', runtime_override={}, **extra),
            dict(deployment_id=10, version_id=22, package_id=2, package_key='good', status='running', runtime_override={})]
    class Repo:
        async def fetch_all(self, *args): return []
        async def list_deployments(self): return rows
        async def get_version_bundle(self, version):
            return bad if version == 21 else bundle(symbol='MES', primary='1m')
    return StrategySpecService(repository=Repo()), rows


@pytest.mark.asyncio
async def test_unrelated_bad_clock_does_not_poison_healthy_symbol():
    subject, _ = service(bundle())
    records = await subject.active_risk_runtime_records_for_symbol('mes')
    assert len(records) == 1
    assert records[0]['metadata']['deploymentId'] == 10
    assert records[0]['metadata']['symbols'] == ['MES']


@pytest.mark.asyncio
async def test_same_symbol_bad_clock_still_fails_closed():
    subject, _ = service(bundle())
    with pytest.raises(ValueError, match='Multi-timeframe StrategySpec requires'):
        await subject.active_risk_runtime_records_for_symbol('MNQ')


@pytest.mark.asyncio
async def test_symbol_override_to_requested_asset_still_fails_closed():
    subject, _ = service(bundle(), symbol_override='MES')
    with pytest.raises(ValueError, match='Multi-timeframe StrategySpec requires'):
        await subject.active_risk_runtime_records_for_symbol('MES')


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [
    {'riskManagementSpec': {'target': {'symbols': ['MES']}}},
    {'exitEngineSpec': {'strategyEESpec': {'target': {'symbols': 'MES'}}}},
    {'riskManagementSpec': {'target': {'symbols': ['*']}}},
    {'riskManagementSpec': {'target': {'allSymbols': True}}},
    {'riskManagementSpec': {'target': {'symbols': 123}}},
    {'riskManagementSpec': 'invalid'},
])
async def test_overlay_targets_or_unknown_shapes_cannot_hide_invalid_clock(payload):
    subject, rows = service(bundle())
    rows[0]['runtime_override'] = {'riskEeOverlay': payload}
    with pytest.raises(ValueError, match='Multi-timeframe StrategySpec requires'):
        await subject.active_risk_runtime_records_for_symbol('MES')


@pytest.mark.asyncio
async def test_manifest_universe_target_is_conservatively_included():
    subject, _ = service(bundle(universe={'symbols': ['MES']}))
    with pytest.raises(ValueError, match='Multi-timeframe StrategySpec requires'):
        await subject.active_risk_runtime_records_for_symbol('MES')


@pytest.mark.asyncio
async def test_missing_targets_never_assumed_unrelated():
    subject, _ = service(bundle(subscriptions=False))
    with pytest.raises(ValueError, match='requires a bars subscription timeframe'):
        await subject.active_risk_runtime_records_for_symbol('MES')


@pytest.mark.asyncio
async def test_unparseable_bundle_remains_fail_closed():
    subject, _ = service(bundle())
    async def missing(_): raise ValueError('unreadable frozen bundle')
    subject.repository.get_version_bundle = missing
    with pytest.raises(ValueError, match='unreadable frozen bundle'):
        await subject.active_risk_runtime_records_for_symbol('MES')


@pytest.mark.asyncio
async def test_http_unrelated_succeeds_related_stays_503():
    subject, _ = service(bundle())
    app = FastAPI()
    app.state.strategy_spec_service = subject
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        unrelated = await client.get('/internal/runtime/risk-ee-spec', params={'symbol': 'MES'})
        assert unrelated.status_code == 200
        assert len(unrelated.json()['records']) == 1
        related = await client.get('/internal/runtime/risk-ee-spec', params={'symbol': 'MNQ'})
        assert related.status_code == 503
        assert related.json()['detail'] == 'risk_ee_spec_snapshot_unavailable'


@pytest.mark.asyncio
async def test_base_risk_target_cannot_be_hidden_by_other_subscriptions():
    candidate = bundle()
    candidate.normalized_spec.risk_management_spec.target = {'symbols': ['MES']}
    subject, _ = service(candidate)
    with pytest.raises(ValueError, match='Multi-timeframe StrategySpec requires'):
        await subject.active_risk_runtime_records_for_symbol('MES')


@pytest.mark.asyncio
@pytest.mark.parametrize('override', ['invalid', {'riskEeOverlay': 'invalid'}])
async def test_unknown_override_shape_is_not_filtered(override):
    subject, rows = service(bundle())
    rows[0]['runtime_override'] = override
    with pytest.raises(ValueError, match='Multi-timeframe StrategySpec requires'):
        await subject.active_risk_runtime_records_for_symbol('MES')


@pytest.mark.asyncio
async def test_skip_does_not_mutate_frozen_clock_or_redis_registration():
    candidate = bundle()
    before = candidate.normalized_spec.model_dump(mode='json')
    subject, rows = service(candidate)
    await subject.active_risk_runtime_records_for_symbol('MES')
    assert candidate.normalized_spec.model_dump(mode='json') == before
    assert rows[0]['runtime_override'] == {}
    assert candidate.normalized_spec.primary_timeframe is None


@pytest.mark.asyncio
async def test_native_lot_snapshot_isolates_invalid_same_symbol_owner():
    subject, rows = service(bundle(symbol='MES'))
    unavailable = []
    records = await subject.active_risk_runtime_records_for_symbol(
        'MES', unavailable_deployments=unavailable,
    )
    assert [item['metadata']['deploymentId'] for item in records] == [10]
    assert unavailable == [{'deploymentId': 9, 'versionId': 21, 'code': 'risk_ee_spec_invalid'}]
    # Do not repair or invent the missing clock in the frozen strategy.
    assert rows[0]['runtime_override'] == {}
    from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry, build_spec_runtime_record
    registry = SpecRiskRuntimeRegistry()
    registry.replace_for_symbol('MES', [build_spec_runtime_record(item) for item in records])
    assert registry.resolve_by_strategy_identity(symbol='MES', identities=['spec-deployment:10']) is not None
    assert registry.resolve_by_strategy_identity(symbol='MES', identities=['spec-deployment:9']) is None


@pytest.mark.asyncio
async def test_native_http_snapshot_reports_invalid_owner_and_never_false_empty():
    subject, _ = service(bundle(symbol='MES'))
    app = FastAPI()
    app.state.strategy_spec_service = subject
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        result = await client.get('/internal/runtime/risk-ee-spec', params={
            'symbol': 'MES', 'isolate_invalid_deployments': 'true',
        })
        assert result.status_code == 200
        assert result.json()['unavailableDeployments'][0]['deploymentId'] == 9
        assert len(result.json()['records']) == 1
        # The strict consumer still refuses the incomplete snapshot.
        assert (await client.get('/internal/runtime/risk-ee-spec', params={'symbol': 'MES'})).status_code == 503
        subject, _ = service(bundle())
        app.state.strategy_spec_service = subject
        assert (await client.get('/internal/runtime/risk-ee-spec', params={
            'symbol': 'MNQ', 'isolate_invalid_deployments': 'true',
        })).status_code == 503


@pytest.mark.asyncio
async def test_native_isolation_does_not_hide_repository_outage():
    subject, _ = service(bundle())
    async def unavailable(_):
        raise RuntimeError('database unavailable')
    subject.repository.get_version_bundle = unavailable
    with pytest.raises(RuntimeError, match='database unavailable'):
        await subject.active_risk_runtime_records_for_symbol('MES', unavailable_deployments=[])
