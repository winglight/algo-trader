from __future__ import annotations

import pytest

from src.common.schemas import StrategySpecDocument, StrategySpecMetadata
from src.strategy_spec_service.schemas import StrategySpecCreateFromSpecRequest
from src.strategy_spec_service.service import StrategySpecService


class _PackageKeyRepository:
    def __init__(self, existing_keys: set[str]) -> None:
        self._existing_keys = existing_keys

    async def get_package_by_key(self, package_key: str) -> dict[str, object] | None:
        if package_key in self._existing_keys:
            return {"id": 1, "package_key": package_key}
        return None


@pytest.mark.asyncio
async def test_cloud_import_allocates_new_local_package_key_for_existing_workflow() -> None:
    service = StrategySpecService(
        repository=_PackageKeyRepository(
            {
                "cloud-workspace-workflow-a-v2",
                "cloud-workspace-workflow-a-v2-2",
            }
        )  # type: ignore[arg-type]
    )

    package_key = await service._allocate_unique_import_package_key(
        "cloud-workspace-workflow-a-v2"
    )

    assert package_key == "cloud-workspace-workflow-a-v2-3"


def test_update_retargets_downloaded_bundle_to_selected_local_package_key() -> None:
    service = StrategySpecService()
    spec = StrategySpecDocument(
        metadata=StrategySpecMetadata(workflowId="workflow-a", name="Workflow A")
    )
    bundle = service._build_bundle_from_spec(
        StrategySpecCreateFromSpecRequest(
            packageKey="remote-workflow-a",
            versionLabel="v2",
            name="Workflow A",
            normalizedSpec=spec,
        )
    )

    retargeted = service._retarget_bundle_package_key(bundle, "local-workflow-a-v1")

    assert bundle.release_metadata.package_key == "remote-workflow-a"
    assert retargeted.release_metadata.package_key == "local-workflow-a-v1"
    assert retargeted.release_metadata.signature is not None


def test_strategy_spec_accepts_null_strategy_ee_template_id() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "workflow-a", "name": "Workflow A"},
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "strategyEESpec": {
                    "templateId": None,
                    "runtime": {"timeframe": "5m"},
                },
            },
        }
    )

    assert spec.exit_engine_spec is not None
    assert spec.exit_engine_spec.strategy_ee_spec is not None
    assert spec.exit_engine_spec.strategy_ee_spec.template_id is None
