from __future__ import annotations

import httpx
import pytest

from src.common.schemas import StrategySpecDocument, StrategySpecMetadata
from src.strategy_spec_service.schemas import StrategySpecCreateFromSpecRequest, StrategySpecUpdateCheckRequest
from src.strategy_spec_service.service import StrategySpecService


class _PackageKeyRepository:
    def __init__(self, existing_keys: set[str]) -> None:
        self._existing_keys = existing_keys

    async def get_package_by_key(self, package_key: str) -> dict[str, object] | None:
        if package_key in self._existing_keys:
            return {"id": 1, "package_key": package_key}
        return None


class _UpdateCheckRepository:
    async def list_packages(self) -> list[dict[str, object]]:
        return [{"id": 1, "package_key": "cloud-workflow-a", "latest_version_id": 7, "latest_version_label": "v7"}]

    async def get_version(self, version_id: int) -> dict[str, object] | None:
        if version_id != 7:
            return None
        return {"id": 7, "spec_hash": "local-spec-hash", "remote_version_label": "v7"}

    async def get_version_bundle(self, version_id: int) -> None:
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


@pytest.mark.asyncio
async def test_cloud_import_treats_missing_deployments_endpoint_as_optional() -> None:
    service = StrategySpecService()

    transport = httpx.MockTransport(
        lambda request: httpx.Response(404, json={"detail": "not found"})
    )
    async with httpx.AsyncClient(transport=transport) as client:
        payload = await service._fetch_optional_json(
            client,
            "http://cloud.test/strategy-studio/spec/deployments",
            error_prefix="cloud workflow deployment request failed",
            allowed_status_codes={404},
        )

    assert payload is None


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


@pytest.mark.asyncio
async def test_check_updates_uses_remote_workflow_change_note_as_release_notes() -> None:
    service = StrategySpecService(
        repository=_UpdateCheckRepository(),  # type: ignore[arg-type]
        cloud_base_url="http://cloud.test",
    )

    async def _resolve_remote_workflow_identity(**kwargs):  # type: ignore[no-untyped-def]
        return ("workflow-a", "workspace-a", "cloud-workflow-a")

    async def _fetch_remote_workflow_versions(**kwargs):  # type: ignore[no-untyped-def]
        return [
            {
                "version": 8,
                "updatedAt": "2026-06-10T01:02:03+00:00",
                "isLatestVersion": True,
                "changeNote": "Adjusted TrendTracker thresholds",
            }
        ]

    async def _fetch_remote_workflow_version_spec(**kwargs):  # type: ignore[no-untyped-def]
        return (
            object(),
            StrategySpecDocument(metadata=StrategySpecMetadata(workflowId="workflow-a", name="Workflow A")),
        )

    service._resolve_remote_workflow_identity = _resolve_remote_workflow_identity  # type: ignore[method-assign]
    service._fetch_remote_workflow_versions = _fetch_remote_workflow_versions  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = _fetch_remote_workflow_version_spec  # type: ignore[method-assign]

    response = await service.check_updates(StrategySpecUpdateCheckRequest(packageIds=[1]))

    assert len(response.items) == 1
    assert response.items[0].release_notes == "Adjusted TrendTracker thresholds"
