import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.strategy_studio_service.api as strategy_studio_api
from src.strategy_studio_service.api import _research_source_id_from_workflow_metadata
from src.strategy_studio_service.application import (
    _effective_coded_signal_execution_mode,
    _should_auto_configure_redis,
    _studio_redis_channel_mappings,
    _studio_redis_forward_channels,
    _studio_websocket_allowed_topics,
    create_app,
)
from src.strategy_studio_service.config import (
    StrategyStudioServiceSettings,
    load_strategy_studio_service_settings,
)
from src.strategy_studio_service.repository import StrategyStudioWorkflowDefinitionStore
from src.strategy_studio_service.research_schemas import StudioResearchBatchRunSummary
from src.strategy_studio_service.schemas import (
    StrategyStudioSpecMigrationResponse,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowDetailResponse,
    StrategyStudioWorkflowListResponse,
    StrategyStudioWorkflowNode,
)
from src.strategy_studio_service.service import StrategyStudioService


def test_worker_mode_enables_coded_signal_execution_inside_worker_container() -> None:
    settings = StrategyStudioServiceSettings(coded_signal_execution_mode="disabled")

    assert _effective_coded_signal_execution_mode(settings, worker_mode=True) == "in_process"


def test_main_service_keeps_coded_signal_execution_disabled() -> None:
    settings = StrategyStudioServiceSettings(coded_signal_execution_mode="disabled")

    assert _effective_coded_signal_execution_mode(settings, worker_mode=False) == "disabled"


def test_strategy_studio_app_exposes_research_websocket_topic() -> None:
    settings = StrategyStudioServiceSettings()
    app = create_app(settings)

    assert app.state.auth_optional is True
    assert app.state.anonymous_username == settings.default_owner_user_id
    assert "/ws/events" in {route.path for route in app.routes}


def test_strategy_studio_research_websocket_accepts_anonymous_subscription() -> None:
    app = create_app(StrategyStudioServiceSettings())
    client = TestClient(app)

    with client.websocket_connect("/ws/events") as websocket:
        welcome = websocket.receive_json()
        websocket.send_json({"action": "subscribe", "topics": ["strategy_studio.research"]})
        ack = websocket.receive_json()

    assert welcome["type"] == "welcome"
    assert welcome["username"] == "guest"
    assert ack == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["strategy_studio.research"],
    }


def test_strategy_studio_notifications_use_isolated_redis_channel() -> None:
    channels = ("strategy_studio.research", "strategy_studio.run", "notifications")

    assert "notifications" in _studio_websocket_allowed_topics(channels)
    assert "notifications" not in _studio_redis_forward_channels(channels)
    assert "cloud.strategy_studio.notifications" in _studio_redis_forward_channels(channels)
    assert _studio_redis_channel_mappings() == {
        "cloud.strategy_studio.notifications": "notifications",
    }


def test_strategy_studio_websocket_accepts_notifications_subscription() -> None:
    settings = StrategyStudioServiceSettings(
        websocket_channels=("strategy_studio.research", "strategy_studio.run")
    )
    app = create_app(settings)
    client = TestClient(app)

    with client.websocket_connect("/ws/events") as websocket:
        websocket.receive_json()
        websocket.send_json({"action": "subscribe", "topics": ["notifications"]})
        ack = websocket.receive_json()

    assert ack == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["notifications"],
    }


def test_strategy_studio_redis_requires_dedicated_url() -> None:
    inherited_only = load_strategy_studio_service_settings(
        {"REDIS_URL": "redis://127.0.0.1:6379/0"}
    )
    dedicated = load_strategy_studio_service_settings(
        {"STRATEGY_STUDIO_REDIS_URL": "redis://127.0.0.1:6379/2"}
    )

    assert inherited_only.redis_url is None
    assert _should_auto_configure_redis(inherited_only, {}) is False
    assert dedicated.redis_url == "redis://127.0.0.1:6379/2"
    assert _should_auto_configure_redis(dedicated, {}) is True


def test_strategy_studio_uses_cloud_service_registry_by_default() -> None:
    settings = load_strategy_studio_service_settings({})

    assert settings.service_discovery_registry_key == "cloud:services:registry"
    assert settings.service_registry_key == "cloud:services:registry"


def test_cloud_workflow_list_requires_authenticated_owner_scope(monkeypatch) -> None:
    class _Service:
        async def list_workflows_async(self, **_kwargs):  # type: ignore[no-untyped-def]
            return StrategyStudioWorkflowListResponse(items=[])

    monkeypatch.setattr(strategy_studio_api, "_get_service", lambda _request: _Service())
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    client = TestClient(app)

    missing = client.get("/strategy-studio/workflows")
    guest = client.get(
        "/strategy-studio/workflows",
        headers={"X-Cloud-User-Id": "guest", "X-Cloud-Tenant-Id": "public-cloud"},
    )

    assert missing.status_code == 401
    assert guest.status_code == 401


def test_cloud_workflow_list_accepts_authenticated_admin_principal(monkeypatch) -> None:
    seen: dict[str, str] = {}

    class _Service:
        async def list_workflows_async(self, **kwargs):  # type: ignore[no-untyped-def]
            seen.update({"owner": kwargs["owner_user_id"], "tenant": kwargs["tenant_id"]})
            return StrategyStudioWorkflowListResponse(items=[])

    monkeypatch.setattr(strategy_studio_api, "_get_service", lambda _request: _Service())
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    client = TestClient(app)

    response = client.get(
        "/strategy-studio/workflows",
        headers={
            "X-Cloud-User-Id": "user_admin",
            "X-Cloud-Tenant-Id": "tenant_admin",
            "X-Cloud-Session-Id": "session_admin",
        },
    )

    assert response.status_code == 200
    assert seen == {"owner": "user_admin", "tenant": "tenant_admin"}


def test_cloud_workflow_write_routes_pass_authenticated_owner_scope(monkeypatch) -> None:
    calls: list[tuple[str, str, str]] = []
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-cloud", name="Cloud Workflow", nodes=[], edges=[])

    class _Service:
        def workflow_owner_scope(self, _workflow_id):  # type: ignore[no-untyped-def]
            return "user_cloud", "tenant_cloud"

        async def update_workflow_metadata(self, _workflow, *, owner_user_id, tenant_id):  # type: ignore[no-untyped-def]
            calls.append(("metadata", owner_user_id, tenant_id))
            return StrategyStudioWorkflowDetailResponse(
                workflow=workflow,
                ownerUserId=owner_user_id,
                tenantId=tenant_id,
            )

        async def archive_workflow(self, _workflow_id, *, owner_user_id, tenant_id):  # type: ignore[no-untyped-def]
            calls.append(("archive", owner_user_id, tenant_id))
            return StrategyStudioWorkflowDetailResponse(
                workflow=workflow,
                ownerUserId=owner_user_id,
                tenantId=tenant_id,
            )

        async def migrate_workflow_spec_v2(self, _workflow_id, _payload, *, owner_user_id, tenant_id):  # type: ignore[no-untyped-def]
            calls.append(("migrate", owner_user_id, tenant_id))
            return StrategyStudioSpecMigrationResponse(
                migrationId="risk-ee-v2-test",
                changedPaths=[],
                workflow=workflow,
            )

    monkeypatch.setattr(strategy_studio_api, "_get_service", lambda _request: _Service())
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    client = TestClient(app)
    headers = {"X-Cloud-User-Id": "user_cloud", "X-Cloud-Tenant-Id": "tenant_cloud", "X-Cloud-Session-Id": "session_cloud"}
    payload = {"workflow": workflow.model_dump(by_alias=True)}

    metadata = client.put("/strategy-studio/workflows/wf-cloud/metadata", headers=headers, json=payload)
    archive = client.post("/strategy-studio/workflows/wf-cloud/archive", headers=headers)
    migrate = client.post("/strategy-studio/workflows/wf-cloud/migrate-spec-v2", headers=headers, json={"apply": True})

    assert metadata.status_code == 200
    assert archive.status_code == 200
    assert migrate.status_code == 200
    assert calls == [
        ("metadata", "user_cloud", "tenant_cloud"),
        ("archive", "user_cloud", "tenant_cloud"),
        ("migrate", "user_cloud", "tenant_cloud"),
    ]


def test_strategy_studio_websocket_auth_optional_can_be_disabled(monkeypatch) -> None:
    monkeypatch.setenv("STRATEGY_STUDIO_WEBSOCKET_AUTH_OPTIONAL", "false")

    settings = load_strategy_studio_service_settings({})
    app = create_app(settings)

    assert settings.websocket_auth_optional is False
    assert app.state.auth_optional is False


def test_workflow_metadata_research_source_id_extraction() -> None:
    assert _research_source_id_from_workflow_metadata({"researchSourceId": " src_abc "}) == "src_abc"
    assert _research_source_id_from_workflow_metadata({"research_source_id": "src_legacy"}) == "src_legacy"
    assert _research_source_id_from_workflow_metadata({"researchSourceId": ""}) is None


def test_save_workflow_route_creates_from_agent_draft_and_links_research_source(tmp_path, monkeypatch) -> None:
    class FakeResearchService:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def apply_action(self, source_id: str, request) -> None:  # noqa: ANN001
            self.calls.append({"source_id": source_id, "request": request})

    monkeypatch.setattr(strategy_studio_api, "StudioResearchService", FakeResearchService)
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    app.state.strategy_studio_service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    research_service = FakeResearchService()
    app.state.strategy_studio_research_service = research_service
    client = TestClient(app)

    response = client.put(
        "/strategy-studio/workflows/agent-draft-17d80ff6c8",
        headers={
            "X-Cloud-User-Id": "user_cloud",
            "X-Cloud-Tenant-Id": "tenant_cloud",
            "X-Cloud-Session-Id": "session_cloud",
            "X-Cloud-Entitlements": "studio.workflow.max_count=3",
        },
        json={
            "changeNote": "Save agent-generated workflow draft",
            "workflow": {
                "workflowId": "agent-draft-17d80ff6c8",
                "name": "Idea Draft Workflow",
                "tags": ["agent-generated"],
                "status": "draft",
                "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "5m", "timezone": "America/New_York"},
                "workflowConfig": {"runtimeMode": "research", "timezone": "America/New_York", "liveTradingEnabled": False},
                "universeSpec": {"symbols": ["MNQ"], "primaryTimeframe": "5m", "currency": "USD"},
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "bars:MNQ:5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "historyLookback": "180d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "runtimeSpecs": {
                    "riskSpec": {"schemaVersion": "risk.v2", "riskSpecId": "risk.test", "mode": "enforce", "rules": []},
                    "eeSpec": {
                        "schemaVersion": "ee.v2",
                        "eeSpecId": "ee.test",
                        "mode": "enforce",
                        "strategyEESpec": {"enabled": True, "rules": []},
                    },
                    "orderSpec": {"schemaVersion": "order.v2"},
                },
                "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": False},
                "outputContract": {"type": "generic_object", "publishable": False},
                "nodes": [
                    {
                        "nodeId": "bars",
                        "type": "source.market_bars",
                        "title": "Bars",
                        "enabled": True,
                        "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                    },
                    {
                        "nodeId": "features",
                        "type": "feature.indicator_pack",
                        "title": "Features",
                        "enabled": True,
                        "config": {
                            "derivedFeatures": {
                                "inSession": "time >= '09:30:00' && time < '16:00:00'"
                            }
                        },
                    },
                ],
                "edges": [
                    {
                        "fromNodeId": "bars",
                        "toNodeId": "features",
                        "toInputKey": "bars",
                        "fromPath": "$.data.bars",
                    }
                ],
                "outputNodeId": "bars",
                "metadata": {"researchSourceId": "src_idea_123"},
                "origin": {"sourceType": "agent_generated"},
            },
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    saved_workflow_id = payload["workflow"]["workflowId"]
    assert saved_workflow_id.startswith("wf-")
    assert saved_workflow_id != "agent-draft-17d80ff6c8"
    node_configs = client.get(
        f"/strategy-studio/workflows/{saved_workflow_id}/node-configs",
        headers={
            "X-Cloud-User-Id": "user_cloud",
            "X-Cloud-Tenant-Id": "tenant_cloud",
            "X-Cloud-Session-Id": "session_cloud",
        },
    )
    assert node_configs.status_code == 200, node_configs.text
    saved_features = next(node for node in node_configs.json()["nodes"] if node["nodeId"] == "features")
    assert saved_features["config"]["derivedFeatures"]["inSession"] == "time >= '09:30:00' and time < '16:00:00'"
    assert payload["workflow"]["metadata"]["researchSourceId"] == "src_idea_123"
    assert payload["workflow"]["metadata"]["sourceDraftWorkflowId"] == "agent-draft-17d80ff6c8"
    assert len(research_service.calls) == 1
    assert research_service.calls[0]["source_id"] == "src_idea_123"
    assert research_service.calls[0]["request"].linked_workflow_id == saved_workflow_id


def test_save_manual_agent_draft_creates_even_if_a_stale_draft_id_exists(tmp_path) -> None:
    draft_id = "agent-draft-stale1234"
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    asyncio.run(
        workflow_store.save_workflow(
            StrategyStudioWorkflowDefinition(workflowId=draft_id, name="Stale draft"),
            owner_user_id="another_user",
            tenant_id="another_tenant",
        )
    )
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    app.state.strategy_studio_service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    response = TestClient(app).put(
        f"/strategy-studio/workflows/{draft_id}",
        headers={
            "X-Cloud-User-Id": "user_cloud",
            "X-Cloud-Tenant-Id": "tenant_cloud",
            "X-Cloud-Session-Id": "session_cloud",
            "X-Cloud-Entitlements": "studio.workflow.max_count=3",
        },
        json={
            "workflow": {
                "workflowId": draft_id,
                "name": "Manual workflow",
                "nodes": [],
                "edges": [],
                "origin": {"sourceType": "manual"},
                "metadata": {"generatedFrom": "manual_user_input"},
            }
        },
    )

    assert response.status_code == 200
    saved = response.json()["workflow"]
    assert saved["workflowId"].startswith("wf-")
    assert saved["workflowId"] != draft_id
    assert saved["metadata"]["sourceDraftWorkflowId"] == draft_id


def test_default_trendtracker_workflow_provisioning_is_user_scoped_and_idempotent(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    async def scenario() -> tuple[object, object, list[tuple[object, str, str, object]]]:
        first, first_created = await service.ensure_default_trendtracker_workflow(
            owner_user_id="user_trial",
            tenant_id="tenant_trial",
        )
        second, second_created = await service.ensure_default_trendtracker_workflow(
            owner_user_id="user_trial",
            tenant_id="tenant_trial",
        )
        return (first, second, workflow_store.list_owner_records(), first_created, second_created)

    first, second, records, first_created, second_created = asyncio.run(scenario())

    assert first_created is True
    assert second_created is False
    assert first.workflow.workflow_id == second.workflow.workflow_id
    assert first.workflow.workflow_id.startswith("wf-default-trendtracker-")
    assert first.workflow.name == "TrendTracker Strategy Workflow"
    assert first.workflow.metadata["provisionedDefault"] == "trendtracker"
    assert first.workflow.metadata["sourceWorkflowId"] == "trend-tracker-v1"
    assert any(node.node_id == "trend-tracker" and node.config.get("hmaLen") == 30 for node in first.workflow.nodes)
    scoped_records = [
        workflow
        for workflow, owner_user_id, tenant_id, _updated_at in records
        if owner_user_id == "user_trial" and tenant_id == "tenant_trial"
    ]
    assert len(scoped_records) == 1


def test_workflow_node_config_projection_returns_real_config_while_detail_is_safe(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-node-config-projection",
        name="Node Config Projection",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="features_5m",
                type="feature.indicator_pack",
                title="Features 5m",
                config={"hmaLen": 55, "rsiLen": 14},
            )
        ],
    )
    asyncio.run(
        workflow_store.save_workflow(
            workflow,
            owner_user_id="user_cloud",
            tenant_id="tenant_cloud",
        )
    )
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    app.state.strategy_studio_service = service
    client = TestClient(app)

    headers = {"X-Cloud-User-Id": "user_cloud", "X-Cloud-Tenant-Id": "tenant_cloud", "X-Cloud-Session-Id": "session_cloud"}
    detail = client.get("/strategy-studio/workflows/wf-node-config-projection", headers=headers)
    projection = client.get("/strategy-studio/workflows/wf-node-config-projection/node-configs", headers=headers)

    assert detail.status_code == 200
    assert detail.json()["workflow"]["nodes"][0]["config"] == {}
    assert projection.status_code == 200
    assert projection.json()["nodes"] == [
        {"nodeId": "features_5m", "config": {"hmaLen": 55, "rsiLen": 14}}
    ]


def test_workflow_source_save_endpoint_awaits_async_service_call(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-source-save", name="Before source save")
    asyncio.run(workflow_store.save_workflow(workflow, owner_user_id="user_cloud", tenant_id="tenant_cloud"))
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    app.state.strategy_studio_service = service
    client = TestClient(app)

    response = client.put(
        "/strategy-studio/workflows/wf-source-save/source",
        headers={"X-Cloud-User-Id": "user_cloud", "X-Cloud-Tenant-Id": "tenant_cloud", "X-Cloud-Session-Id": "session_cloud"},
        json={"sourceText": '{"patch":{"name":"After source save"}}'},
    )

    assert response.status_code == 200, response.text
    assert response.json()["normalizedWorkflow"]["name"] == "After source save"


def test_market_bars_node_config_patch_regenerates_subscription_id(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-market-bars-config-patch",
        name="Market Bars Config Patch",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "SPY", "timeframe": "1d", "subscriptionId": "SPY|bar_1d"},
            )
        ],
    )
    asyncio.run(workflow_store.save_workflow(workflow, owner_user_id="user_cloud", tenant_id="tenant_cloud"))

    symbol_response = service.apply_workflow_node_config_patch(
        workflow.workflow_id,
        "bars",
        operation="set",
        path=["symbol"],
        value="MNQ",
    )
    symbol_config = symbol_response.normalized_workflow.nodes[0].config
    assert symbol_config["subscriptionId"] == "MNQ|bar_1d"

    timeframe_response = service.apply_workflow_node_config_patch(
        workflow.workflow_id,
        "bars",
        operation="set",
        path=["timeframe"],
        value="5m",
    )
    timeframe_config = timeframe_response.normalized_workflow.nodes[0].config
    assert timeframe_config["subscriptionId"] == "MNQ|bar_5m"


def test_internal_default_workflow_route_requires_service_secret(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    app = FastAPI()
    app.include_router(strategy_studio_api.router)
    app.state.settings = StrategyStudioServiceSettings(cloud_service_shared_secret="shared-secret")
    app.state.strategy_studio_service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    client = TestClient(app)

    forbidden = client.post(
        "/internal/admin/studio/users/default-workflow",
        json={"userId": "user_trial", "tenantId": "tenant_trial"},
    )
    created = client.post(
        "/internal/admin/studio/users/default-workflow",
        headers={"X-Cloud-Service-Secret": "shared-secret"},
        json={"userId": "user_trial", "tenantId": "tenant_trial"},
    )
    idempotent = client.post(
        "/internal/admin/studio/users/default-workflow",
        headers={"X-Cloud-Service-Secret": "shared-secret"},
        json={"userId": "user_trial", "tenantId": "tenant_trial"},
    )

    assert forbidden.status_code == 403
    assert created.status_code == 200
    assert created.json()["created"] is True
    assert created.json()["workflowName"] == "TrendTracker Strategy Workflow"
    assert idempotent.status_code == 200
    assert idempotent.json()["created"] is False
    assert idempotent.json()["workflowId"] == created.json()["workflowId"]


def test_research_batch_run_summary_accepts_scope_fields() -> None:
    summary = StudioResearchBatchRunSummary.model_validate({
        "runId": "idea_batch_test",
        "tenantId": "tenant_admin",
        "userId": "user_admin",
        "status": "queued",
        "initial": {},
        "totals": {},
        "evaluationResults": [],
        "errors": [],
        "logs": [],
    })

    assert summary.tenant_id == "tenant_admin"
    assert summary.user_id == "user_admin"
