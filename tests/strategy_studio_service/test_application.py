from fastapi.testclient import TestClient

from src.strategy_studio_service.api import _research_source_id_from_workflow_metadata
from src.strategy_studio_service.application import (
    _effective_coded_signal_execution_mode,
    _studio_redis_channel_mappings,
    _studio_redis_forward_channels,
    _studio_websocket_allowed_topics,
    create_app,
)
from src.strategy_studio_service.config import (
    StrategyStudioServiceSettings,
    load_strategy_studio_service_settings,
)
from src.strategy_studio_service.research_schemas import StudioResearchBatchRunSummary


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
    assert "strategy_studio.notifications" in _studio_redis_forward_channels(channels)
    assert _studio_redis_channel_mappings() == {
        "strategy_studio.notifications": "notifications",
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


def test_research_batch_run_summary_accepts_scope_fields() -> None:
    summary = StudioResearchBatchRunSummary.model_validate({
        "runId": "idea_batch_test",
        "tenantId": "tenant_admin",
        "workspaceId": "guest-default-workspace",
        "userId": "user_admin",
        "status": "queued",
        "initial": {},
        "totals": {},
        "evaluationResults": [],
        "errors": [],
        "logs": [],
    })

    assert summary.tenant_id == "tenant_admin"
    assert summary.workspace_id == "guest-default-workspace"
    assert summary.user_id == "user_admin"
