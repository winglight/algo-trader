from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.strategy_spec_service.combination_reports import CombinationReports
from tests.strategy_spec_service.test_combination_capability import Repository, Bundle


@pytest.mark.asyncio
async def test_explicit_version_is_frozen_even_when_package_latest_is_different():
    repo=Repository()
    repo.get_version=AsyncMock(return_value={"package_id":1,"version_label":"retained-version"})
    repo.bundles[12]=Bundle('retained')
    client=SimpleNamespace(get_definition=AsyncMock(return_value={"name":"Small Cap","revision":1,"definition_hash":"frozen"}))
    reports=CombinationReports(repo,SimpleNamespace(_agent_signal_nodes=lambda bundle:False),screeners_client=client)
    snapshot,token,bundle=await reports.preview('small',1,version_id=12)
    assert snapshot['versionId']==12
    assert snapshot['versionLabel']=='retained-version'
    assert bundle.identity=='retained' and token
    assert repo.loaded_versions==[12]


@pytest.mark.asyncio
async def test_version_from_another_package_is_rejected_before_loading_bundle():
    repo=Repository()
    repo.get_version=AsyncMock(return_value={"package_id":2,"version_label":"wrong"})
    client=SimpleNamespace(get_definition=AsyncMock(return_value={"name":"Small Cap"}))
    reports=CombinationReports(repo,SimpleNamespace(),screeners_client=client)
    with pytest.raises(ValueError,match='VERSION_MISMATCH'):
        await reports.preview('small',1,version_id=22)
    assert repo.loaded_versions==[]
