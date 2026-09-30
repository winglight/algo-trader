from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.schemas import StrategyPackageBundle, StrategySpecDocument
from src.strategy_spec_service.api import router
from src.strategy_spec_service.schemas import (
    StrategySpecPerformanceDetailResponse,
    StrategySpecRuntimeLogGroupsResponse,
)
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_spec_service.schemas import StrategySpecCreateFromSpecRequest


def _invalid_bundle_payload() -> dict[str, object]:
    return {
        "manifest": {"schemaVersion": "spec.v2", "packageType": "STRATEGY_DEFINITION_PACKAGE"},
        "normalizedSpec": {
            "metadata": {"workflowId": "legacy-workflow", "name": "Legacy"},
            "stageGraphSpec": {
                "nodes": [{"nodeId": "agent", "type": "decision.agent_signal", "title": "Agent"}],
                "edges": [],
            },
            "strategyV3Projection": {"executionPreference": {"old": True}},
            "specHash": "stored-hash",
        },
        "releaseMetadata": {
            "packageKey": "legacy-package",
            "versionLabel": "v1",
            "specHash": "stored-hash",
            "compilerVersion": "old",
            "exportedAt": "2026-09-01T00:00:00Z",
            "exportedBy": "test",
        },
    }


class _InvalidBundleRepository:
    def __init__(self) -> None:
        self.payload = _invalid_bundle_payload()

    async def get_package(self, _package_id: int) -> dict[str, object]:
        return {
            "id": 13,
            "package_key": "legacy-package",
            "name": "Legacy",
            "schema_version": "spec.v2",
            "package_type": "STRATEGY_DEFINITION_PACKAGE",
            "lifecycle_status": "published",
            "source_type": "import",
            "latest_version_id": 48,
        }

    async def get_deployment(self, _deployment_id: int) -> dict[str, object]:
        return {
            "deployment_id": 15,
            "package_id": 13,
            "version_id": 48,
            "package_key": "legacy-package",
            "package_name": "Legacy",
            "deployment_version": 1,
            "version_no": 1,
            "version_label": "v1",
            "runtime_profile_key": "local",
            "status": "running",
            "runtime_override": {},
            "runtime_state": {},
            "subscription_bindings": [],
            "compatibility_snapshot": {},
            "deployment_validation": {},
            "created_at": "2026-09-01T00:00:00Z",
            "updated_at": "2026-09-01T00:00:00Z",
        }

    async def get_version_bundle_payload(self, _version_id: int) -> dict[str, object]:
        return self.payload

    async def get_version_bundle(self, _version_id: int) -> StrategyPackageBundle:
        return StrategyPackageBundle.model_validate(self.payload)


@pytest.mark.asyncio
async def test_invalid_stored_bundle_read_views_return_200_without_enabling_edits() -> None:
    repository = _InvalidBundleRepository()
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]

    async def performance(**_kwargs):
        return StrategySpecPerformanceDetailResponse(scope="deployment", deploymentId=15)

    async def runtime_logs(*_args, **_kwargs):
        return StrategySpecRuntimeLogGroupsResponse()

    service._build_performance_detail = performance  # type: ignore[method-assign]
    service.get_runtime_log_groups = runtime_logs  # type: ignore[method-assign]
    app = FastAPI()
    app.state.strategy_spec_service = service
    app.include_router(router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        package_response = await client.get("/spec/packages/13")
        summary_deployment_response = await client.get("/spec/deployments/15")
        deployment_response = await client.get("/spec/deployments/15/detail")
        summary_response = await client.get("/spec/deployments/15/risk-ee/summary")
        editable_response = await client.get("/spec/versions/48/risk-ee/editable")

    assert package_response.status_code == 200
    assert summary_deployment_response.status_code == 200
    assert package_response.json()["agentStrategy"] is True
    assert deployment_response.status_code == 200
    assert summary_response.status_code == 200
    assert editable_response.status_code == 409
    assert "normalizedSpec" in editable_response.json()["detail"]
    summary = deployment_response.json()["riskEESummary"]
    assert summary["validation"]["ok"] is False
    assert summary["supportsHotReload"] is False
    assert summary["requiresDeploymentUpdate"] is True
    assert summary["validation"]["issues"]


def test_parallel_main_protection_error_identifies_rules_and_repair() -> None:
    raw = _invalid_bundle_payload()
    raw["normalizedSpec"]["strategyV3Projection"] = {
        "exitLifecycle": {
            "rules": [
                {"ruleId": "giveback", "semantic": "profit_giveback.percent", "enabled": True},
                {"ruleId": "trailing", "semantic": "trailing_stop.atr", "enabled": True},
            ]
        }
    }
    summary = StrategySpecService._build_invalid_stored_spec_summary(
        {"deployment_id": 15, "version_id": 48},
        [{"loc": ("normalizedSpec", "exitLifecycle"), "msg": "multiple protectors"}],
        raw,
    )

    issue = summary.validation.issues[0]
    assert issue.path == "normalizedSpec.strategyV3Projection.exitLifecycle.rules"
    assert "giveback (profit_giveback.percent)" in issue.message
    assert "trailing (trailing_stop.atr)" in issue.message
    assert "save a new strategy version" in issue.message


def test_runtime_workflow_builds_without_retired_order_and_simulation_specs() -> None:
    service = StrategySpecService()
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "without-retired-specs", "name": "Current"},
            "orderSpec": {"legacy": True},
            "simulationSpec": {"legacy": True},
        }
    )
    bundle = service._build_bundle_from_spec(
        StrategySpecCreateFromSpecRequest(
            packageKey="without-retired-specs",
            versionLabel="v1",
            name="Current",
            normalizedSpec=spec,
        )
    )

    workflow = service._build_workflow_definition(bundle, {})

    assert "orderSpec" not in workflow.runtime_specs.model_dump(by_alias=True)
    assert "simulationSpec" not in workflow.model_dump(by_alias=True)
