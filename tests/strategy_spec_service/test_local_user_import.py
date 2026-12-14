"""User provenance is explicit; changing provenance never starts a deployment."""
import json
from unittest.mock import AsyncMock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ati_shared_sdk.common.schemas import StrategySpecDocument, compute_strategy_spec_hash
from ati_shared_sdk.common.schemas.strategy_package_bundle import StrategySpecReleaseMetadata
from ati_shared_sdk.common.strategy_bundle_signing import sign_release_metadata
from src.strategy_spec_service.api import router
from src.strategy_spec_service.schemas import StrategySpecCreateFromSpecRequest
from src.strategy_spec_service.service import StrategySpecService

@pytest.fixture
def local(tmp_path):
    repo = type('Repository', (), {})()
    repo.import_bundle = AsyncMock(return_value={'version_label': 'v1'})
    repo.create_deployment = AsyncMock()
    service = StrategySpecService(repository=repo, require_bundle_signature=True, bundle_signature_secret='')
    from ati_shared_sdk.common.historical_runtime.local_example import create_example
    directory = tmp_path / 'synthetic'
    create_example(directory)
    workflow = json.loads((directory / 'workflow.json').read_text())
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    exit_spec = compile_strategy_v3_exit(workflow['runtimeSpecs']['eeSpec'], timeframe='5m').model_dump(by_alias=True, mode='json')
    for node in workflow['nodes']:
        if node['nodeId'] == 'signals': node['outputObjectType'] = 'trade_signal_batch'
    request = StrategySpecCreateFromSpecRequest(packageKey='local-example', versionLabel='v1', name='Local example',
        normalizedSpec=StrategySpecDocument.model_validate({'metadata': {'workflowId': 'local-example', 'name': 'Local example'},
            'exitEngineSpec': exit_spec,
            'dataSubscriptionSpec': {'subscriptions': [{'subscriptionId': 'QQQ|bar_5m', 'symbol': 'QQQ', 'timeframe': '5m', 'stream': 'bars', 'historyLookback': '500 bars'}]},
            'stageGraphSpec': {key: workflow[key] for key in ('nodes','edges','outputNodeId')}}))
    bundle = service._build_bundle_from_spec(request, local_user=True).model_dump(by_alias=True, mode='json')
    app = FastAPI(); app.state.strategy_spec_service = service; app.include_router(router)
    return repo, service, bundle, TestClient(app)

@pytest.mark.parametrize('transfer', ['json', 'file'])
def test_unsigned_local_package_imports_without_cloud_or_trust_secret(local, transfer):
    repo, _, bundle, client = local
    bundle['manifest']['metricsSpec'] = {'untrustedMetric': 123}
    response = client.post('/spec/packages/import', json={'bundle': bundle, 'source': 'local_user'}) if transfer == 'json' else client.post(
        '/spec/packages/import', files={'file': ('local.json', json.dumps(bundle), 'application/json')}, data={'source': 'local_user'})
    assert response.status_code == 200, response.text
    assert response.json()['accepted'] is True, response.text
    saved = repo.import_bundle.await_args.kwargs
    assert saved['source'] == 'local_user'
    assert saved['bundle'].manifest.metadata['origin'] == 'LOCAL_USER'
    assert saved['bundle'].manifest.metadata['platformCertified'] is False
    assert saved['bundle'].manifest.metrics_spec == {}
    repo.create_deployment.assert_not_awaited()

@pytest.mark.parametrize('source', ['manual_upload', 'cloud_release', 'inline_json'])
def test_existing_signed_release_paths_still_reject_missing_signatures(local, source):
    repo, _, bundle, client = local
    response = client.post('/spec/packages/import', json={'bundle': bundle, 'source': source})
    assert response.status_code == 200 and not response.json()['accepted']
    assert any(issue['path'] == 'bundle.releaseMetadata.signature' for issue in response.json()['issues'])
    repo.import_bundle.assert_not_awaited()

@pytest.mark.parametrize('source, provenance', [
    ('local_user', {'researchValidationStatus': 'UNVERIFIED'}),
    ('manual_upload', {'sourceKind': 'BRANCH_STRATEGY_DEFINITION'}),
])
def test_research_only_audit_packages_cannot_be_installed_from_file(local, source, provenance):
    repo, service, bundle, client = local
    bundle['manifest']['metadata']['auditProvenance'] = provenance
    if source == 'manual_upload':
        service._bundle_signature_secret = 'fixture-signing-key'
        release = StrategySpecReleaseMetadata.model_validate(bundle['releaseMetadata'])
        release.signature = sign_release_metadata(
            release, key_id=service._bundle_signature_key_id, secret=service._bundle_signature_secret,
        )
        bundle['releaseMetadata'] = release.model_dump(by_alias=True, mode='json')

    response = client.post('/spec/packages/import',
        files={'file': ('audit-draft.json', json.dumps(bundle), 'application/json')}, data={'source': source})

    assert response.status_code == 200, response.text
    assert response.json()['accepted'] is False
    assert [issue['path'] for issue in response.json()['issues'] if issue['severity'] == 'error'] == [
        'bundle.manifest.metadata.auditProvenance',
    ]
    repo.import_bundle.assert_not_awaited()
    repo.create_deployment.assert_not_awaited()

@pytest.mark.parametrize('change', ['hash', 'capability', 'empty'])
def test_local_source_does_not_bypass_hash_or_execution_checks(local, change):
    repo, _, bundle, client = local
    if change == 'hash': bundle['releaseMetadata']['specHash'] = '0' * 64
    elif change == 'capability':
        bundle['normalizedSpec']['stageGraphSpec']['nodes'] = [{'nodeId': 'unsupported', 'type': 'source.execution_feedback', 'title': 'Fills', 'config': {}}]
    else: bundle['normalizedSpec']['stageGraphSpec']['nodes'] = []
    if change != 'hash':
        bundle['releaseMetadata']['specHash'] = compute_strategy_spec_hash(StrategySpecDocument.model_validate(bundle['normalizedSpec']))
    result = client.post('/spec/packages/import', json={'bundle': bundle, 'source': 'local_user'})
    assert result.status_code == 200 and not result.json()['accepted']
    repo.import_bundle.assert_not_awaited()


def test_self_created_spec_is_packaged_and_imported_without_a_cloud_signer(local):
    import asyncio
    repo, service, bundle, _ = local
    service._build_bundle_save_response = AsyncMock(return_value="saved-local-version")
    request = StrategySpecCreateFromSpecRequest(packageKey='local-generated', versionLabel='v1', name='Local generated',
        normalizedSpec=bundle['normalizedSpec'])
    assert asyncio.run(service.create_package_from_spec(request)) == 'saved-local-version'
    saved = repo.import_bundle.await_args.kwargs
    assert saved['source'] == 'local_user'
    assert saved['bundle'].release_metadata.signature is None
    assert saved['bundle'].manifest.metadata['origin'] == 'LOCAL_USER'
    repo.create_deployment.assert_not_awaited()
