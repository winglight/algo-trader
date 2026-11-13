from types import SimpleNamespace
import pytest
from src.strategy_spec_service.screener_bindings import SaveBinding, ScreenerBindings


class Repository:
    def __init__(self):
        self.rows = []
        self.usage = "SCREENER"

    async def get_version(self, version):
        return {"package_id": version, "spec_hash": str(version)}

    async def get_version_bundle(self, _):
        return SimpleNamespace(normalized_spec=SimpleNamespace(metadata=SimpleNamespace(usage=self.usage)))

    async def execute(self, sql, args):
        assert "screener_strategy_bindings" in sql and "INSERT" in sql
        identity, screener, package, version, definition, spec, policy = args
        if any(r["screener_id"] == screener and r["version_id"] == version for r in self.rows):
            return
        self.rows.append(dict(binding_id=identity, screener_id=screener, package_id=package,
                             version_id=version, definition_hash=definition, spec_hash=spec,
                             selection_policy=policy, enabled=False, revision=1,
                             strategy_name=f"template {package}", version_label="v1"))

    async def fetch_all(self, sql, args):
        return [row for row in self.rows if row["screener_id"] == args[0]]


@pytest.mark.asyncio
async def test_binding_count_is_unbounded_and_saves_never_enable_trading():
    repo = Repository()
    service = ScreenerBindings(repo)
    for version in range(1, 21):
        response = await service.save(SaveBinding(screenerId="small", packageId=version, versionId=version),
                                      definition={"definition_hash": "original-screening-identity"})
        assert response["executionStarted"] is False
    assert len(response["items"]) == 20
    assert all(not b["enabled"] for b in response["items"])
    # Retried saves preserve original definition evidence instead of retargeting it.
    await service.save(SaveBinding(screenerId="small", packageId=1, versionId=1),
                       definition={"definition_hash": "changed"})
    assert len(repo.rows) == 20
    assert repo.rows[0]["definition_hash"] == "original-screening-identity"


@pytest.mark.asyncio
async def test_rejects_wrong_package_and_non_screener_versions_before_writes():
    repo = Repository()
    service = ScreenerBindings(repo)
    with pytest.raises(ValueError, match="VERSION_MISMATCH"):
        await service.save(SaveBinding(screenerId="small", packageId=1, versionId=2), definition={})
    repo.usage = "GENERAL"
    with pytest.raises(ValueError, match="TEMPLATE_REQUIRED"):
        await service.save(SaveBinding(screenerId="small", packageId=1, versionId=1), definition={})
    assert repo.rows == []


@pytest.mark.asyncio
async def test_dedicated_template_cannot_start_through_legacy_deployment_creation():
    from unittest.mock import AsyncMock
    from src.strategy_spec_service.service import StrategySpecService
    service = object.__new__(StrategySpecService)
    service._repository = SimpleNamespace(get_package=AsyncMock(return_value={"id": 1}),
        get_version=AsyncMock(return_value={"package_id": 1}))
    service._get_version_bundle_or_raise = AsyncMock(return_value=SimpleNamespace(
        normalized_spec=SimpleNamespace(metadata=SimpleNamespace(usage="SCREENER"))))
    with pytest.raises(ValueError, match="requires_portfolio_binding"):
        await service.create_deployment(SimpleNamespace(package_id=1, version_id=1))
