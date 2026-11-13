from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
async def test_definition_detail_exposes_saved_screener_contract_without_creating_a_run():
    contract = {'schemaVersion': 'ati-screener-strategy.v1', 'name': 'Saved template',
                'pattern': 'ORB15', 'risk': {'perTradeLoss': '50'}}
    package = dict(id=4, package_key='test-package', name='Saved template',
                   schema_version='v1', package_type='STRATEGY_PACKAGE', lifecycle_status='published',
                   source_type='local_user', usage='SCREENER', latest_version_id=8)
    repository = SimpleNamespace(get_package=AsyncMock(return_value=package),
        get_version_bundle_payload=AsyncMock(return_value={'normalizedSpec': {
            'screenerStrategySpec': contract, 'stageGraphSpec': {'nodes': []}}}))
    service = object.__new__(StrategySpecService)
    service._repository = repository
    response = await service.get_package(4)
    assert response.model_dump(by_alias=True)['screenerStrategy'] == contract
    assert response.package.usage == 'SCREENER'
    assert response.agent_strategy is False
    repository.get_version_bundle_payload.assert_awaited_once_with(8)


@pytest.mark.asyncio
async def test_dynamic_template_preview_never_builds_a_fixed_symbol_workflow():
    from ati_shared_sdk.common.schemas import StrategySpecDocument
    from src.copilot_service.compiler import compile_workflow
    from tests.copilot_service.test_screener_contract import dedicated
    from src.strategy_spec_service.combination_reports import CombinationReports
    service = object.__new__(StrategySpecService)
    service._build_workflow_definition = AsyncMock(side_effect=AssertionError('dynamic program is not a fixed-symbol workflow'))
    spec = StrategySpecDocument.model_validate(compile_workflow(dedicated())['normalizedSpec'])
    bundle = SimpleNamespace(normalized_spec=spec, release_metadata=SimpleNamespace(spec_hash=spec.spec_hash),
                             manifest=SimpleNamespace(package_type='STRATEGY_DEFINITION_PACKAGE'))
    repo = SimpleNamespace(get_package=AsyncMock(return_value={'id': 4, 'name': spec.metadata.name,
        'latest_version_id': 8, 'latest_version_label': 'v1'}),
        get_version=AsyncMock(return_value={'package_id': 4, 'version_label': 'v1'}),
        get_version_bundle=AsyncMock(return_value=bundle))
    screeners = SimpleNamespace(get_definition=AsyncMock(return_value={'name': 'Small Cap', 'revision': 1, 'definition_hash': 'test-definition'}))
    snapshot, token, retained = await CombinationReports(repo, service, screeners_client=screeners).preview('test-screener', 4, 8)
    assert snapshot['usage'] == 'SCREENER' and snapshot['versionId'] == 8 and token
    assert retained is bundle
    service._build_workflow_definition.assert_not_called()
