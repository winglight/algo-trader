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
