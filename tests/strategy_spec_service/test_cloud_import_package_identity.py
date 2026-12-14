from __future__ import annotations

from types import SimpleNamespace
from typing import Mapping
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.schemas import StrategySpecDocument, StrategySpecMetadata
from ati_shared_sdk.common.spec_compatibility import (
    SpecUpgradeRequiredError,
    cloud_workflow_upgrade_guidance,
)
from src.strategy_spec_service.api import router as strategy_spec_router
from src.strategy_spec_service.schemas import (
    StrategySpecCreateFromSpecRequest,
    StrategySpecCloudWorkflowImportRequest,
    StrategySpecCloudWorkflowListResponse,
    StrategySpecImportResponse,
    StrategySpecImportSummary,
    StrategySpecInstallUpdateRequest,
    StrategySpecPackageDetailResponse,
    StrategySpecUpdateCheckRequest,
)
from src.strategy_spec_service.service import (
    CloudAuthorizationRequiredError,
    StrategySpecService,
)


def _strategy_spec_with_input_alias(alias: str | None) -> StrategySpecDocument:
    return StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "workflow-a", "name": "Workflow A"},
            "stageGraphSpec": {
                "nodes": [
                    {
                        "nodeId": "features",
                        "type": "feature.indicator_pack",
                        "title": "Features",
                        "outputObjectType": "feature_set",
                    },
                    {
                        "nodeId": "decision",
                        "type": "decision.signal_rule_engine",
                        "title": "Decision",
                        "outputObjectType": "decision_result",
                    },
                ],
                "edges": [
                    {
                        "fromNodeId": "features",
                        "toNodeId": "decision",
                        "toInputKey": "features",
                        "toInputAlias": alias,
                        "fromPath": "$",
                    }
                ],
                "outputNodeId": "decision",
            },
        }
    )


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


class _UpdateCheckRemoteVersionRepository:
    def __init__(self, local_spec: StrategySpecDocument | None = None) -> None:
        self.local_spec = local_spec or StrategySpecDocument(
            metadata=StrategySpecMetadata(workflowId="workflow-a", name="Workflow A")
        )

    async def list_packages(self) -> list[dict[str, object]]:
        return [{"id": 1, "package_key": "cloud-workflow-a", "latest_version_id": 18, "latest_version_label": "v18"}]

    async def get_version(self, version_id: int) -> dict[str, object] | None:
        if version_id != 18:
            return None
        return {"id": 18, "spec_hash": "same-spec-hash", "remote_version_label": "v38"}

    async def get_version_bundle(self, version_id: int) -> SimpleNamespace | None:
        if version_id != 18:
            return None
        return SimpleNamespace(normalized_spec=self.local_spec)


class _InstallUpdateRepository:
    async def get_package(self, package_id: int) -> dict[str, object] | None:
        if package_id != 7:
            return None
        return {
            "id": 7,
            "package_key": "local-workflow-a",
            "latest_version_id": 15,
        }

    async def get_version(self, version_id: int) -> dict[str, object] | None:
        if version_id != 15:
            return None
        return {
            "id": 15,
            "package_id": 7,
            "version_label": "v15",
            "remote_workflow_id": "workflow-a",
            "remote_context_id": "context-a",
            "remote_package_key": "cloud-workflow-a",
        }

    async def get_version_by_label(self, package_id: int, version_label: str) -> dict[str, object] | None:
        if package_id != 7 or version_label != "v16":
            return None
        return {
            "id": 16,
            "package_id": package_id,
            "package_key": "local-workflow-a",
            "package_name": "Workflow A",
            "version_no": 16,
            "version_label": "v16",
            "state": "active",
            "schema_version": "spec.v2",
            "spec_hash": "remote-spec-hash",
            "import_source": "cloud_release",
            "import_bundle_hash": "bundle-hash",
        }


class _SameVersionInstallUpdateRepository(_InstallUpdateRepository):
    def __init__(self, local_spec: StrategySpecDocument) -> None:
        self.local_spec = local_spec

    async def get_version_bundle(self, version_id: int) -> SimpleNamespace | None:
        raise AssertionError("The old installed bundle must not be validated before replacement")

    async def get_version_bundle_payload(self, version_id: int) -> dict | None:
        raise AssertionError("Updates must not read old content for comparison")

    async def get_version_by_label(
        self, package_id: int, version_label: str
    ) -> dict[str, object] | None:
        if package_id != 7 or version_label != "v15-rfixture":
            return None
        return {
            "id": 16,
            "package_id": package_id,
            "package_key": "local-workflow-a",
            "package_name": "Workflow A",
            "version_no": 16,
            "version_label": "v15-rfixture",
            "remote_version_label": "v15",
            "state": "active",
            "schema_version": "spec.v2",
            "spec_hash": "refreshed-spec-hash",
            "import_source": "cloud_release",
            "import_bundle_hash": "bundle-hash",
        }


@pytest.mark.asyncio
async def test_remote_workflow_identity_uses_persisted_cloud_workflow_id() -> None:
    service = StrategySpecService(repository=_InstallUpdateRepository())  # type: ignore[arg-type]

    identity = await service._resolve_remote_workflow_identity(
        package={"latest_version_id": 15, "package_key": "local-workflow-a"},
        latest_version={
            "remote_workflow_id": "workflow-a",
            "remote_package_key": "cloud-workflow-a",
        },
    )

    assert identity == ("workflow-a", "cloud-workflow-a")


@pytest.mark.asyncio
async def test_remote_workflow_identity_does_not_use_spec_metadata_as_cloud_id() -> None:
    service = StrategySpecService(repository=_InstallUpdateRepository())  # type: ignore[arg-type]

    identity = await service._resolve_remote_workflow_identity(
        package={"latest_version_id": 15, "package_key": "local-workflow-a"},
        latest_version={"remote_package_key": "cloud-workflow-a"},
    )

    assert identity == "local cloud workflow link is missing; re-import the workflow from Cloud Specs"


class _CloudWorkflowListService(StrategySpecService):
    def __init__(self) -> None:
        super().__init__()
        self.cloud_base_url: str | None = None
        self.cloud_request_headers: dict[str, str] | None = None

    async def list_cloud_workflows(
        self,
        cloud_base_url: str | None = None,
        cloud_request_headers: Mapping[str, str] | None = None,
    ) -> StrategySpecCloudWorkflowListResponse:
        self.cloud_base_url = cloud_base_url
        self.cloud_request_headers = dict(cloud_request_headers or {})
        return StrategySpecCloudWorkflowListResponse(items=[])


def test_select_remote_workflow_version_prefers_active_latest_marker_over_highest_version() -> None:
    service = StrategySpecService(repository=SimpleNamespace(), cloud_base_url="http://cloud.test")

    selected = service._select_remote_workflow_version(
        [
            {"version": 36, "isActiveVersion": False, "isLatestVersion": False},
            {"version": 32, "isActiveVersion": True, "isLatestVersion": True},
            {"version": 35, "isActiveVersion": False, "isLatestVersion": False},
        ]
    )

    assert selected is not None
    assert selected["version"] == 32


@pytest.mark.asyncio
async def test_cloud_workflow_list_uses_startup_gateway_and_ignores_request_override() -> None:
    service = StrategySpecService(cloud_base_url="http://remote-cloud.test")
    captured_urls: list[str] = []
    captured_cookie: list[str | None] = []

    service._cloud_authorization_headers = lambda: {  # type: ignore[method-assign]
        "cookie": "cloud_session=bound-token"
    }

    async def _fetch_json(client, url, *, error_prefix):  # type: ignore[no-untyped-def]
        captured_urls.append(url)
        captured_cookie.append(client.headers.get("cookie"))
        return {
            "items": [
                {
                    "workflowId": "workflow-a",
                    "name": "Workflow A",
                    "symbol": "MNQ",
                    "timeframe": "5m",
                    "versionNumber": 4,
                    "sourceType": "imported",
                    "sourceAuditId": "audit-a",
                    "sourceAuditTitle": "Saved Audit",
                    "sourceBranchTitle": "Validated branch",
                    "latestBacktest": {"totalPnl": -123.45, "annualizedReturn": 1.75, "sharpeRatio": 0},
                }
            ]
        }

    service._fetch_json = _fetch_json  # type: ignore[method-assign]

    response = await service.list_cloud_workflows(
        cloud_base_url="http://127.0.0.1:8200"
    )

    assert len(response.items) == 1
    item = response.items[0].model_dump(by_alias=True)
    assert (item["symbol"], item["timeframe"], item["versionNumber"]) == ("MNQ", "5m", 4)
    assert (item["sourceAuditId"], item["sourceAuditTitle"], item["sourceBranchTitle"]) == (
        "audit-a", "Saved Audit", "Validated branch",
    )
    assert item["latestBacktest"] == {"totalPnl": -123.45, "annualizedReturn": 1.75, "sharpeRatio": 0}
    assert captured_urls == ["http://remote-cloud.test/strategy-studio/workflows"]
    assert captured_cookie == ["cloud_session=bound-token"]


@pytest.mark.asyncio
async def test_cloud_workflow_list_ignores_internal_platform_url() -> None:
    service = StrategySpecService()
    captured_urls: list[str] = []
    service._cloud_authorization_headers = lambda: {}  # type: ignore[method-assign]

    async def _fetch_json(client, url, *, error_prefix):  # type: ignore[no-untyped-def]
        captured_urls.append(url)
        return {"items": []}

    service._fetch_json = _fetch_json  # type: ignore[method-assign]

    response = await service.list_cloud_workflows(
        cloud_base_url="http://cloud-platform:8201"
    )

    assert response.items == []
    assert captured_urls == [
        "https://ati-gateway.broyustudio.com/strategy-studio/workflows"
    ]


@pytest.mark.asyncio
async def test_cloud_workflow_list_keeps_items_without_context_identity() -> None:
    service = StrategySpecService()

    async def _fetch_json(client, url, *, error_prefix):  # type: ignore[no-untyped-def]
        return {
            "items": [
                {
                    "workflowId": "workflow-without-source-context",
                    "name": "Workflow Without Source Context",
                    "status": "draft",
                }
            ]
        }

    service._fetch_json = _fetch_json  # type: ignore[method-assign]

    response = await service.list_cloud_workflows(
        cloud_base_url="http://cloud-gateway:8200"
    )

    assert len(response.items) == 1
    assert response.items[0].workflow_id == "workflow-without-source-context"


def test_cloud_workflow_list_route_ignores_gateway_header() -> None:
    app = FastAPI()
    service = _CloudWorkflowListService()
    app.state.strategy_spec_service = service
    app.include_router(strategy_spec_router)

    response = TestClient(app).get(
        "/spec/cloud/workflows",
        headers={"x-ati-cloud-gateway-url": "http://127.0.0.1:8200"},
    )

    assert response.status_code == 200
    assert response.json() == {"items": []}
    assert service.cloud_base_url is None
    assert service.cloud_request_headers is not None
    assert service.cloud_request_headers["x-ati-cloud-gateway-url"] == "http://127.0.0.1:8200"


@pytest.mark.asyncio
async def test_cloud_workflow_list_uses_the_request_bound_session() -> None:
    service = StrategySpecService()
    captured_cookie: list[str | None] = []

    async def _fetch_json(client, url, *, error_prefix):  # type: ignore[no-untyped-def]
        captured_cookie.append(client.headers.get("cookie"))
        return {"items": []}

    service._fetch_json = _fetch_json  # type: ignore[method-assign]

    await service.list_cloud_workflows(
        cloud_base_url="http://localhost:8200",
        cloud_request_headers={
            "x-ati-cloud-session-token": "bound-session-token",
            "x-ati-cloud-session-cookie-name": "ati_cloud_session",
        },
    )

    assert captured_cookie == ["ati_cloud_session=bound-session-token"]


def test_version_bundle_plaintext_routes_are_not_public() -> None:
    app = FastAPI()
    app.state.strategy_spec_service = StrategySpecService()
    app.include_router(strategy_spec_router)
    client = TestClient(app)

    assert client.get("/spec/versions/7/bundle").status_code == 404
    assert client.put("/spec/versions/7/bundle", json={"bundle": {}}).status_code == 404


@pytest.mark.asyncio
async def test_research_only_audit_version_is_stopped_before_spec_download(monkeypatch):
    service = StrategySpecService(cloud_base_url="http://cloud.test")
    monkeypatch.setattr(service, "_cloud_authorization_headers_for_request", lambda _: {})
    detail = {"activeVersionNumber": 4, "workflow": {"name": "Audit snapshot", "metadata": {
        "auditProvenance": {"researchValidationStatus": "UNVERIFIED", "sourceKind": "BRANCH_STRATEGY_DEFINITION"},
    }}}
    read = AsyncMock(return_value=detail)
    monkeypatch.setattr(service, "_fetch_json", read)
    save = AsyncMock()
    monkeypatch.setattr(service, "import_bundle", save)

    with pytest.raises(ValueError, match="research-only"):
        await service.import_cloud_workflow(StrategySpecCloudWorkflowImportRequest(workflowId="audit-example"))
    assert read.await_count == 1
    assert read.await_args.args[1].endswith("/workflows/audit-example")
    save.assert_not_awaited()

    read.reset_mock()
    async with httpx.AsyncClient() as client:
        version = await service._fetch_remote_workflow_version_spec(
            client=client, cloud_base_url="http://cloud.test", workflow_id="audit-example", version=4)
    assert "research-only" in version
    assert read.await_count == 1
    assert read.await_args.args[1].endswith("/workflows/audit-example/versions/4")


@pytest.mark.asyncio
@pytest.mark.parametrize("provenance", [None, {"researchValidationStatus": "APPROVED"}])
async def test_released_cloud_workflow_reads_the_pinned_trading_spec(monkeypatch, provenance):
    service = StrategySpecService(cloud_base_url="http://cloud.test")
    spec = StrategySpecDocument(metadata=StrategySpecMetadata(workflowId="workflow-example", name="Trading workflow"))
    detail = {"workflow": {"name": "Trading workflow", "metadata": {"auditProvenance": provenance}}}
    read = AsyncMock(side_effect=[detail, spec.model_dump(mode="json", by_alias=True)])
    monkeypatch.setattr(service, "_fetch_json", read)

    async with httpx.AsyncClient() as client:
        _, downloaded = await service._fetch_remote_workflow_version_spec(
            client=client, cloud_base_url="http://cloud.test", workflow_id="workflow-example", version=4)
    assert downloaded == spec
    assert read.await_args.args[1].endswith("/spec?workflow_id=workflow-example&version=4")


@pytest.mark.asyncio
async def test_cloud_import_allocates_new_local_package_key_for_existing_workflow() -> None:
    service = StrategySpecService(
        repository=_PackageKeyRepository(
            {
                "cloud-context-workflow-a-v2",
                "cloud-context-workflow-a-v2-2",
            }
        )  # type: ignore[arg-type]
    )

    package_key = await service._allocate_unique_import_package_key(
        "cloud-context-workflow-a-v2"
    )

    assert package_key == "cloud-context-workflow-a-v2-3"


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


def test_cloud_authorization_headers_reuse_local_license_session(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ATI_CLOUD_SESSION_COOKIE_NAME", "cloud_session")
    monkeypatch.setenv("ATI_CLOUD_SESSION_TOKEN", "token-from-bound-local-env")

    service = StrategySpecService()

    assert service._cloud_authorization_headers() == {
        "cookie": "cloud_session=token-from-bound-local-env"
    }


def test_cloud_authorization_headers_forward_private_gateway_authorization() -> None:
    service = StrategySpecService()

    assert service._cloud_authorization_headers_for_request(
        {"x-ati-cloud-authorization": "Bearer forwarded-runtime-token"}
    ) == {"authorization": "Bearer forwarded-runtime-token"}


def test_cloud_authorization_headers_prefer_runtime_access_token(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ati_shared_sdk.common import license_state
    from ati_shared_sdk.common.license_state import LocalLicenseManager

    manager = LocalLicenseManager.default()
    manager.save_state(
        {
            **license_state._default_state(install_secret="test-install-secret"),
            "cloud_authorization": {
                "enabled": True,
                "gateway_url": "http://cloud.test",
                "session_token": "session-token",
                "runtime_access_token": "runtime-token",
            },
        }
    )

    service = StrategySpecService()

    assert service._cloud_authorization_headers() == {
        "Authorization": "Bearer runtime-token"
    }


@pytest.mark.asyncio
async def test_cloud_fetch_maps_unauthorized_to_cloud_auth_required() -> None:
    service = StrategySpecService()
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"detail": "unauthorized"}))

    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(CloudAuthorizationRequiredError):
            await service._fetch_json(
                client,
                "http://cloud.test/strategy-studio/workflows",
                error_prefix="cloud workflow list request failed",
            )


@pytest.mark.asyncio
async def test_update_check_preserves_cloud_auth_required() -> None:
    service = StrategySpecService()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(401, json={"detail": "unauthorized"})
    )

    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(CloudAuthorizationRequiredError):
            await service._fetch_remote_workflow_active_version(
                client=client,
                cloud_base_url="http://cloud.test",
                workflow_id="workflow-a",
            )


def test_update_check_route_returns_unauthorized_for_expired_cloud_session() -> None:
    app = FastAPI()
    service = StrategySpecService()

    async def _check_updates(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise CloudAuthorizationRequiredError("cloud_auth_required")

    service.check_updates = _check_updates  # type: ignore[method-assign]
    app.state.strategy_spec_service = service
    app.include_router(strategy_spec_router)

    response = TestClient(app).get("/spec/packages/7/updates?channel=stable")

    assert response.status_code == 401
    assert response.json() == {"detail": "cloud_auth_required"}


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


def test_runtime_workflow_reconstruction_preserves_spec_runtime_configuration() -> None:
    service = StrategySpecService()
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "workflow-runtime-specs", "name": "Workflow Runtime Specs"},
            "riskManagementSpec": {
                "schemaVersion": "risk.v2",
                "riskSpecId": "risk.default.minimal_guardrails",
                "mode": "strategy_first",
            },
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "mode": "strategy_first",
                "strategyEESpec": {"runtime": {"timeframe": "5m"}},
            },
            "orderSpec": {
                "schemaVersion": "order.v2",
                "orderSpecId": "order_spec.marketable_limit_exit_protection",
                "entryMode": "MARKETABLE_LIMIT",
            },
            "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": True},
        }
    )
    bundle = service._build_bundle_from_spec(
        StrategySpecCreateFromSpecRequest(
            packageKey="workflow-runtime-specs",
            versionLabel="v1",
            name="Workflow Runtime Specs",
            normalizedSpec=spec,
        )
    )

    workflow = service._build_workflow_definition(bundle, {"symbol_override": "MNQ"})

    assert workflow.runtime_specs.risk_spec["riskSpecId"] == "risk.default.minimal_guardrails"
    assert workflow.runtime_specs.ee_spec["schemaVersion"] == "ee.v2"
    assert workflow.runtime_specs.order_spec["orderSpecId"] == "order_spec.marketable_limit_exit_protection"
    assert workflow.simulation_spec["enabled"] is True
    assert workflow.runtime_bindings["orderIntentRoute"] == "/orders/intent"
    assert bundle.manifest.runtime_specs["riskSpec"]["riskSpecId"] == "risk.default.minimal_guardrails"
    assert bundle.manifest.runtime_specs["eeSpec"]["schemaVersion"] == "ee.v2"
    assert bundle.manifest.runtime_specs["orderSpec"]["orderSpecId"] == "order_spec.marketable_limit_exit_protection"
    assert bundle.manifest.simulation_spec["enabled"] is True


def test_runtime_workflow_reconstruction_preserves_multi_input_aliases() -> None:
    service = StrategySpecService()
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "workflow-aliases", "name": "Workflow Aliases"},
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "mode": "strategy_first",
                "strategyEESpec": {
                    "runtime": {"timeframe": "5m"},
                    "layers": {
                        "risk": [
                            {
                                "ruleId": "hard-stop",
                                "layer": "risk",
                                "type": "hardStop",
                                "params": {
                                    "mode": "fixed_points",
                                    "unit": "points",
                                    "value": 4,
                                },
                            }
                        ]
                    },
                },
            },
            "stageGraphSpec": {
                "nodes": [
                    {
                        "nodeId": "entry-features",
                        "type": "feature.indicator_pack",
                        "title": "Entry Features",
                        "outputObjectType": "feature_set",
                    },
                    {
                        "nodeId": "regime-features",
                        "type": "feature.market_regime_classifier",
                        "title": "Regime Features",
                        "outputObjectType": "feature_set",
                    },
                    {
                        "nodeId": "decision",
                        "type": "decision.signal_rule_engine",
                        "title": "Decision",
                        "outputObjectType": "decision_result",
                        "config": {
                            "version": "signal_rule_engine.dsl.v3",
                            "anchorInput": "entry",
                            "featureSets": [
                                {"inputAlias": "entry", "entryRules": []},
                                {"inputAlias": "regime", "entryRules": []},
                            ],
                        },
                    },
                ],
                "edges": [
                    {
                        "fromNodeId": "entry-features",
                        "toNodeId": "decision",
                        "toInputKey": "features",
                        "toInputAlias": "entry",
                        "fromPath": "$",
                    },
                    {
                        "fromNodeId": "regime-features",
                        "toNodeId": "decision",
                        "toInputKey": "features",
                        "toInputAlias": "regime",
                        "fromPath": "$",
                    },
                ],
                "outputNodeId": "decision",
            },
        }
    )
    bundle = service._build_bundle_from_spec(
        StrategySpecCreateFromSpecRequest(
            packageKey="workflow-aliases",
            versionLabel="v1",
            name="Workflow Aliases",
            normalizedSpec=spec,
        )
    )

    workflow = service._build_workflow_definition(bundle, {"symbol_override": "MNQ"})

    assert [edge.to_input_alias for edge in workflow.edges] == ["entry", "regime"]

    graph = bundle.normalized_spec.stage_graph_spec
    invalid_graph = graph.model_copy(
        update={"edges": [edge.model_copy(update={"to_input_alias": None}) for edge in graph.edges]}
    )
    invalid_spec = bundle.normalized_spec.model_copy(update={"stage_graph_spec": invalid_graph})
    invalid_bundle = bundle.model_copy(update={"normalized_spec": invalid_spec})
    with pytest.raises(ValueError, match="workflow_input_alias_required"):
        service._validate_deployment_workflow(
            invalid_bundle,
            {"symbol_override": "MNQ", "runtime_override": {}},
        )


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
        return ("workflow-a", "cloud-workflow-a")

    async def _fetch_remote_workflow_active_version(**kwargs):  # type: ignore[no-untyped-def]
        return {
            "version": 8,
            "updatedAt": "2026-06-10T01:02:03+00:00",
            "isActiveVersion": True,
            "isLatestVersion": True,
            "changeNote": "Adjusted TrendTracker thresholds",
        }

    async def _fetch_remote_workflow_version_spec(**kwargs):  # type: ignore[no-untyped-def]
        return (
            object(),
            StrategySpecDocument(metadata=StrategySpecMetadata(workflowId="workflow-a", name="Workflow A")),
        )

    service._resolve_remote_workflow_identity = _resolve_remote_workflow_identity  # type: ignore[method-assign]
    service._fetch_remote_workflow_active_version = _fetch_remote_workflow_active_version  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = _fetch_remote_workflow_version_spec  # type: ignore[method-assign]

    response = await service.check_updates(StrategySpecUpdateCheckRequest(packageIds=[1]))

    assert len(response.items) == 1
    assert response.items[0].release_notes == "Adjusted TrendTracker thresholds"


@pytest.mark.asyncio
async def test_check_updates_preserves_actionable_cloud_upgrade_guidance() -> None:
    service = StrategySpecService(
        repository=_UpdateCheckRepository(),  # type: ignore[arg-type]
        cloud_base_url="http://cloud.test",
    )

    async def _resolve_remote_workflow_identity(**kwargs):  # type: ignore[no-untyped-def]
        return ("workflow-a", "cloud-workflow-a")

    async def _fetch_remote_workflow_active_version(**kwargs):  # type: ignore[no-untyped-def]
        return {
            "version": 8,
            "updatedAt": "2026-06-10T01:02:03+00:00",
            "isActiveVersion": True,
            "isLatestVersion": True,
            "changeNote": None,
        }

    async def _fetch_remote_workflow_version_spec(**kwargs):  # type: ignore[no-untyped-def]
        return cloud_workflow_upgrade_guidance(
            workflow_id="workflow-a",
            workflow_version=8,
            technical_reason="unsupported historical risk contract",
        )

    service._resolve_remote_workflow_identity = _resolve_remote_workflow_identity  # type: ignore[method-assign]
    service._fetch_remote_workflow_active_version = _fetch_remote_workflow_active_version  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = _fetch_remote_workflow_version_spec  # type: ignore[method-assign]

    response = await service.check_updates(
        StrategySpecUpdateCheckRequest(packageIds=[1]),
        cloud_request_headers={"x-ati-cloud-session-token": "test-session"},
    )

    item = response.items[0]
    assert item.has_update is False
    assert item.error is not None
    assert item.upgrade_guidance is not None
    assert item.upgrade_guidance.code == "spec_upgrade_required"
    assert item.upgrade_guidance.steps[-1].step_id == "install_update"


@pytest.mark.asyncio
async def test_cloud_409_upgrade_guidance_survives_http_boundary() -> None:
    service = StrategySpecService(repository=SimpleNamespace(), cloud_base_url="http://cloud.test")
    guidance = cloud_workflow_upgrade_guidance(
        workflow_id="workflow-a",
        workflow_version=8,
        technical_reason="unsupported historical risk contract",
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"detail": guidance.model_dump(by_alias=True, mode="json")},
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(SpecUpgradeRequiredError) as caught:
            await service._fetch_json(
                client,
                "http://cloud.test/strategy-studio/spec",
                error_prefix="cloud workflow version spec request failed",
            )

    assert caught.value.guidance.workflow_id == "workflow-a"
    assert caught.value.guidance.steps[1].step_id == "review_and_save"


@pytest.mark.asyncio
@pytest.mark.parametrize(("active_version", "available"), [(38, False), (9, True)])
async def test_check_updates_uses_installed_remote_workflow_version_as_current_version(
    active_version: int, available: bool,
) -> None:
    service = StrategySpecService(
        repository=_UpdateCheckRemoteVersionRepository(),  # type: ignore[arg-type]
        cloud_base_url="http://cloud.test",
    )
    service._cloud_authorization_headers_for_request = lambda headers: {}  # type: ignore[method-assign]

    async def _resolve_remote_workflow_identity(**kwargs):  # type: ignore[no-untyped-def]
        return ("workflow-a", "cloud-workflow-a")

    async def _fetch_remote_workflow_active_version(**kwargs):  # type: ignore[no-untyped-def]
        return {
            "version": active_version,
            "updatedAt": "2026-07-02T14:35:03+00:00",
            "isActiveVersion": True,
            "isLatestVersion": True,
            "changeNote": "Fix V37 no-op EE tuning.",
        }

    async def _fetch_remote_workflow_version_spec(**kwargs):  # type: ignore[no-untyped-def]
        return (
            object(),
            StrategySpecDocument(metadata=StrategySpecMetadata(workflowId="workflow-a", name="Workflow A")),
        )

    service._resolve_remote_workflow_identity = _resolve_remote_workflow_identity  # type: ignore[method-assign]
    service._fetch_remote_workflow_active_version = _fetch_remote_workflow_active_version  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = _fetch_remote_workflow_version_spec  # type: ignore[method-assign]

    response = await service.check_updates(StrategySpecUpdateCheckRequest(packageIds=[1]))

    assert len(response.items) == 1
    item = response.items[0]
    assert item.local_version_label == "v38"
    assert item.current_version_label == "v38"
    assert item.current_workflow_version == 38
    assert item.remote_version_label == f"v{active_version}"
    assert item.remote_workflow_version == active_version
    assert item.has_update is available
    assert item.update_reason is None


@pytest.mark.asyncio
async def test_check_updates_detects_corrected_spec_content_at_same_workflow_version() -> None:
    local_spec = _strategy_spec_with_input_alias(None)
    remote_spec = _strategy_spec_with_input_alias("entry")
    service = StrategySpecService(
        repository=_UpdateCheckRemoteVersionRepository(local_spec),  # type: ignore[arg-type]
        cloud_base_url="http://cloud.test",
    )
    service._cloud_authorization_headers_for_request = lambda headers: {}  # type: ignore[method-assign]

    async def _resolve_remote_workflow_identity(**kwargs):  # type: ignore[no-untyped-def]
        return ("workflow-a", "cloud-workflow-a")

    async def _fetch_remote_workflow_active_version(**kwargs):  # type: ignore[no-untyped-def]
        return {
            "version": 38,
            "updatedAt": "2026-07-02T14:35:03+00:00",
            "isActiveVersion": True,
            "isLatestVersion": True,
            "changeNote": "Correct generated input aliases.",
        }

    async def _fetch_remote_workflow_version_spec(**kwargs):  # type: ignore[no-untyped-def]
        return (object(), remote_spec)

    service._resolve_remote_workflow_identity = _resolve_remote_workflow_identity  # type: ignore[method-assign]
    service._fetch_remote_workflow_active_version = _fetch_remote_workflow_active_version  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = _fetch_remote_workflow_version_spec  # type: ignore[method-assign]

    response = await service.check_updates(StrategySpecUpdateCheckRequest(packageIds=[1]))

    item = response.items[0]
    assert item.current_version_label == "v38"
    assert item.remote_version_label == "v38"
    assert item.has_update is True
    assert item.update_reason == "spec_content_changed"
    assert item.local_spec_hash is not None
    assert item.remote_spec_hash is not None
    assert item.local_spec_hash != item.remote_spec_hash


@pytest.mark.asyncio
async def test_remote_active_version_merges_release_notes_from_version_list() -> None:
    service = StrategySpecService(repository=SimpleNamespace(), cloud_base_url="http://cloud.test")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/strategy-studio/workflows/workflow-a":
            return httpx.Response(
                200,
                json={
                    "workflow": {"workflowId": "workflow-a", "name": "Workflow A"},
                    "versionNumber": 42,
                    "activeVersionNumber": 38,
                    "latestVersionNumber": 42,
                    "updatedAt": "2026-06-23T03:23:06+00:00",
                },
            )
        if request.url.path == "/strategy-studio/workflows/workflow-a/versions":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"version": 42, "isLatestVersion": True, "changeNote": "Newer draft"},
                        {
                            "workflowId": "workflow-a",
                            "version": 38,
                            "changeNote": "Fix V37 no-op EE tuning.",
                            "isActiveVersion": True,
                            "isLatestVersion": True,
                            "updatedAt": "2026-06-23T03:23:06+00:00",
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        active_version = await service._fetch_remote_workflow_active_version(
            client=client,
            cloud_base_url="http://cloud.test",
            workflow_id="workflow-a",
        )

    assert not isinstance(active_version, str)
    assert active_version is not None
    assert active_version["version"] == 38
    assert active_version["changeNote"] == "Fix V37 no-op EE tuning."


@pytest.mark.asyncio
async def test_remote_workflow_spec_requests_do_not_include_context_id() -> None:
    service = StrategySpecService(repository=SimpleNamespace(), cloud_base_url="http://cloud.test")
    captured_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        if request.url.path == "/strategy-studio/workflows/workflow-a/versions/16":
            return httpx.Response(
                200,
                json={"workflow": {"workflowId": "workflow-a", "name": "Workflow A"}},
            )
        if request.url.path == "/strategy-studio/spec":
            return httpx.Response(
                200,
                json={
                    "apiVersion": "strategy.spec/v2",
                    "kind": "StrategySpec",
                    "metadata": {"workflowId": "workflow-a", "name": "Workflow A"},
                },
            )
        if request.url.path == "/strategy-studio/spec/runtime-baseline":
            return httpx.Response(200, json={"runtimeBaseline": {"tradeCount": 12}})
        return httpx.Response(404, json={"detail": "not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        version_spec = await service._fetch_remote_workflow_version_spec(
            client=client,
            cloud_base_url="http://cloud.test",
            workflow_id="workflow-a",
            version=16,
        )
        runtime_baseline = await service._fetch_remote_workflow_runtime_baseline(
            client=client,
            cloud_base_url="http://cloud.test",
            workflow_id="workflow-a",
            version=16,
        )

    assert not isinstance(version_spec, str)
    assert runtime_baseline == {"tradeCount": 12}
    assert captured_urls == [
        "http://cloud.test/strategy-studio/workflows/workflow-a/versions/16",
        "http://cloud.test/strategy-studio/spec?workflow_id=workflow-a&version=16",
        "http://cloud.test/strategy-studio/spec/runtime-baseline?workflow_id=workflow-a&version=16",
    ]


@pytest.mark.asyncio
async def test_install_update_uses_active_remote_version_without_listing_all_versions() -> None:
    service = StrategySpecService(
        repository=_InstallUpdateRepository(),  # type: ignore[arg-type]
        cloud_base_url="http://cloud.test",
    )
    service._cloud_authorization_headers_for_request = lambda headers: {}  # type: ignore[method-assign]
    captured_release_notes: list[str | None] = []
    captured_runtime_baselines: list[dict[str, object] | None] = []

    async def _resolve_remote_workflow_identity(**kwargs):  # type: ignore[no-untyped-def]
        return ("workflow-a", "cloud-workflow-a")

    async def _fetch_remote_workflow_active_version(**kwargs):  # type: ignore[no-untyped-def]
        return {
            "version": 16,
            "isActiveVersion": True,
            "isLatestVersion": True,
            "changeNote": "v16 release notes",
        }

    async def _fetch_remote_workflow_version_spec(**kwargs):  # type: ignore[no-untyped-def]
        return (
            SimpleNamespace(
                name="Workflow A",
                description="Remote workflow",
                tags=["trend"],
            ),
            StrategySpecDocument(
                metadata=StrategySpecMetadata(workflowId="workflow-a", name="Workflow A")
            ),
        )

    async def _fetch_remote_workflow_runtime_baseline(**kwargs):  # type: ignore[no-untyped-def]
        assert kwargs["version"] == 16
        return {
            "sourceType": "backtest",
            "sourceId": "bt-16",
            "baseline": {"tradeCount": 12},
        }

    async def _import_bundle(request, **kwargs):  # type: ignore[no-untyped-def]
        captured_release_notes.append(request.bundle.release_metadata.release_notes)
        captured_runtime_baselines.append(
            request.bundle.manifest.metrics_spec.get("runtimeBaseline")
        )
        return StrategySpecImportResponse(
            ok=True,
            accepted=True,
            summary=StrategySpecImportSummary(
                packageKey="local-workflow-a",
                versionLabel="v16",
                schemaVersion="spec.v2",
                specHash="remote-spec-hash",
                compatibilityReportCount=0,
            ),
        )

    async def _get_package(package_id: int):  # type: ignore[no-untyped-def]
        return StrategySpecPackageDetailResponse.model_validate(
            {
                "package": {
                    "id": package_id,
                    "packageKey": "local-workflow-a",
                    "name": "Workflow A",
                    "schemaVersion": "spec.v2",
                    "packageType": "STRATEGY_DEFINITION_PACKAGE",
                    "lifecycleStatus": "active",
                    "sourceType": "cloud_release",
                    "latestVersionId": 16,
                    "latestVersionNo": 16,
                    "latestVersionLabel": "v16",
                },
            }
        )

    service._resolve_remote_workflow_identity = _resolve_remote_workflow_identity  # type: ignore[method-assign]
    service._fetch_remote_workflow_active_version = _fetch_remote_workflow_active_version  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = _fetch_remote_workflow_version_spec  # type: ignore[method-assign]
    service._fetch_remote_workflow_runtime_baseline = _fetch_remote_workflow_runtime_baseline  # type: ignore[method-assign]
    service.import_bundle = _import_bundle  # type: ignore[method-assign]
    service.get_package = _get_package  # type: ignore[method-assign]

    response = await service.install_update(
        7,
        StrategySpecInstallUpdateRequest(
            channel="stable",
            overwriteExisting=True,
        ),
    )

    assert response.ok is True
    assert captured_release_notes == ["v16 release notes"]
    assert captured_runtime_baselines == [
        {"sourceType": "backtest", "sourceId": "bt-16", "baseline": {"tradeCount": 12}}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("local_content", ["unchanged", "different", "invalid"])
async def test_install_update_returns_local_revision_of_same_workflow_version(local_content: str) -> None:
    local_spec = _strategy_spec_with_input_alias(None)
    remote_spec = _strategy_spec_with_input_alias("entry")
    if local_content == "unchanged":
        local_spec = remote_spec
    service = StrategySpecService(
        repository=_SameVersionInstallUpdateRepository(local_spec),  # type: ignore[arg-type]
        cloud_base_url="http://cloud.test",
    )
    if local_content == "invalid":
        old_payload = local_spec.model_dump(by_alias=True, exclude_none=True, mode="json")
        old_payload["specLayeringMode"] = "strategy_v3"
        old_payload["strategyV3Projection"] = {
            "riskOverlay": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
            "exitLifecycle": {
                "schemaVersion": "strategy-exit-lifecycle.v3",
                "rules": [
                    {"ruleId": "giveback", "layer": "profit", "semantic": "profit_giveback.percent", "enabled": True},
                    {"ruleId": "trailing", "layer": "profit", "semantic": "trailing_stop.atr", "enabled": True},
                ],
            },
        }
        with pytest.raises(ValueError):
            StrategySpecDocument.model_validate(old_payload)

        async def _get_old_payload(_version_id):
            raise AssertionError("Even an invalid old version must not be read before replacement")

        service.repository.get_version_bundle_payload = _get_old_payload
    service._cloud_authorization_headers_for_request = lambda headers: {}  # type: ignore[method-assign]
    captured_overwrite: list[bool] = []

    async def _resolve_remote_workflow_identity(**kwargs):  # type: ignore[no-untyped-def]
        return ("workflow-a", "cloud-workflow-a")

    async def _fetch_remote_workflow_active_version(**kwargs):  # type: ignore[no-untyped-def]
        return {
            "version": 15,
            "isActiveVersion": True,
            "isLatestVersion": True,
            "changeNote": "Correct generated input aliases.",
        }

    async def _fetch_remote_workflow_version_spec(**kwargs):  # type: ignore[no-untyped-def]
        return (
            SimpleNamespace(name="Workflow A", description=None, tags=[]),
            remote_spec,
        )

    async def _fetch_remote_workflow_runtime_baseline(**kwargs):  # type: ignore[no-untyped-def]
        return None

    async def _import_bundle(request, **kwargs):  # type: ignore[no-untyped-def]
        captured_overwrite.append(request.overwrite_existing)
        return StrategySpecImportResponse(
            ok=True,
            accepted=True,
            summary=StrategySpecImportSummary(
                packageKey="local-workflow-a",
                versionLabel="v15-rfixture",
                schemaVersion="spec.v2",
                specHash="refreshed-spec-hash",
                compatibilityReportCount=0,
            ),
        )

    async def _get_package(package_id: int):  # type: ignore[no-untyped-def]
        return StrategySpecPackageDetailResponse.model_validate(
            {
                "package": {
                    "id": package_id,
                    "packageKey": "local-workflow-a",
                    "name": "Workflow A",
                    "schemaVersion": "spec.v2",
                    "packageType": "STRATEGY_DEFINITION_PACKAGE",
                    "lifecycleStatus": "active",
                    "sourceType": "cloud_release",
                    "latestVersionId": 15,
                    "latestVersionNo": 15,
                    "latestVersionLabel": "v15",
                }
            }
        )

    service._resolve_remote_workflow_identity = _resolve_remote_workflow_identity  # type: ignore[method-assign]
    service._fetch_remote_workflow_active_version = _fetch_remote_workflow_active_version  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = _fetch_remote_workflow_version_spec  # type: ignore[method-assign]
    service._fetch_remote_workflow_runtime_baseline = _fetch_remote_workflow_runtime_baseline  # type: ignore[method-assign]
    service.import_bundle = _import_bundle  # type: ignore[method-assign]
    service.get_package = _get_package  # type: ignore[method-assign]

    response = await service.install_update(
        7,
        StrategySpecInstallUpdateRequest(channel="stable", overwriteExisting=False),
    )

    assert response.ok is True
    assert response.version.id == 16
    assert response.version.version_label == "v15-rfixture"
    assert response.version.remote_version_label == "v15"
    assert captured_overwrite == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("pointer", [None, 0, -1, True, 9.5, "9", "draft"])
async def test_remote_active_pointer_must_be_a_positive_integer(pointer) -> None:
    service = StrategySpecService(repository=SimpleNamespace(), cloud_base_url="http://cloud.test")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={
            "versionNumber": 12,
            "latestVersionNumber": 12,
            **({"activeVersionNumber": pointer} if pointer is not None else {}),
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await service._fetch_remote_workflow_active_version(
            client=client, cloud_base_url="http://cloud.test", workflow_id="workflow-a",
        )
    assert isinstance(result, str) and "active version" in result
    assert seen == ["/strategy-studio/workflows/workflow-a"]


@pytest.mark.asyncio
async def test_install_update_rejects_stale_requested_version_before_download() -> None:
    service = StrategySpecService(
        repository=_InstallUpdateRepository(),  # type: ignore[arg-type]
        cloud_base_url="http://cloud.test",
    )

    async def resolve(**kwargs):
        return ("workflow-a", "cloud-workflow-a")

    async def active(**kwargs):
        return {"version": 9}

    async def not_called(**kwargs):
        raise AssertionError("A mismatched check must not fetch or install anything")

    service._resolve_remote_workflow_identity = resolve  # type: ignore[method-assign]
    service._fetch_remote_workflow_active_version = active  # type: ignore[method-assign]
    service._fetch_remote_workflow_version_spec = not_called  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="Studio active version has changed"):
        await service.install_update(7, StrategySpecInstallUpdateRequest(targetVersionLabel="v12"))
