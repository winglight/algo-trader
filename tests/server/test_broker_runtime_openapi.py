from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.routes.broker_runtime import router


def test_broker_runtime_openapi_has_typed_control_plane_contract() -> None:
    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()

    expected = {
        "/runtime/broker-adapters": {"get": "BrokerRuntimeResponse"},
        "/runtime/broker-adapters/selector": {"get": "BrokerSelectorResponse"},
        "/runtime/broker-adapters/{adapter_id}/validate": {
            "post": "BrokerTargetValidationResponse"
        },
        "/runtime/broker-adapters/{adapter_id}/execution-mode": {
            "post": "ExecutionModeChangeResponse"
        },
        "/runtime/broker-adapters/{adapter_id}/provider-api/activate": {
            "post": "ExecutionModeChangeResponse"
        },
        "/runtime/broker-adapters/{adapter_id}/provider-api/deactivate": {
            "post": "ExecutionModeChangeResponse"
        },
        "/runtime/broker-execution-mode-changes/{operation_id}/recover": {
            "post": "ExecutionModeChangeResponse"
        },
        "/runtime/broker-adapters/{adapter_id}/activate": {
            "post": "BrokerSwitchOperationResponse"
        },
        "/runtime/broker-adapter-switches/{operation_id}": {
            "get": "BrokerSwitchOperationResponse"
        },
        "/runtime/broker-adapter-switches/{operation_id}/recover": {
            "post": "BrokerSwitchOperationResponse"
        },
    }
    for path, methods in expected.items():
        assert path in schema["paths"]
        for method, model_name in methods.items():
            operation = schema["paths"][path][method]
            assert operation["summary"]
            success_code = (
                "202"
                if path == "/runtime/broker-adapters/{adapter_id}/activate"
                else "200"
            )
            response_schema = operation["responses"][success_code]["content"][
                "application/json"
            ]["schema"]
            assert response_schema["$ref"].endswith(f"/{model_name}")


def test_broker_adapter_listing_returns_degraded_snapshot_when_control_plane_fails(
    monkeypatch,
) -> None:
    class _Orchestrator:
        async def list_adapters(self):
            raise OSError("All connection attempts failed")

    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    app = FastAPI()
    app.state.broker_switch_orchestrator = _Orchestrator()
    app.include_router(router)

    with TestClient(app) as client:
        response = client.get("/runtime/broker-adapters")

    assert response.status_code == 200
    assert response.json() == {
        "registry_mode": True,
        "active_profile_id": None,
        "profiles": [],
        "switch": None,
        "gate_active": True,
        "control_plane_available": False,
        "error": {
            "code": "broker_switch_preflight_unavailable",
            "message": "All connection attempts failed",
        },
    }


def test_selector_serializes_only_broker_choice_fields(monkeypatch) -> None:
    class _Orchestrator:
        async def list_adapters(self, *, selector=False):
            assert selector
            return {
                "gate_active": False,
                "active_profile_id": "ib",
                "profiles": [{
                    "profile_id": "ib", "display_name": "IB", "enabled": True,
                    "installed": True, "configured": True, "active": True,
                    "current_broker_account_id": "current",
                    "broker_account": {"display_name": "Paper", "balance": 123},
                    "accounts": [{"id": "current"}], "fund_state": {"cash": 123},
                    "capabilities": {"asset_classes": ["EQUITY"], "order_types": ["MARKET"]},
                }],
            }

    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    app = FastAPI()
    app.state.broker_switch_orchestrator = _Orchestrator()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get("/runtime/broker-adapters/selector")
    assert response.status_code == 200
    profile = response.json()["profiles"][0]
    assert profile["broker_account"] == {"display_name": "Paper", "broker_account_masked": None}
    assert profile["current_broker_account_id"] == "current"
    assert profile["capabilities"] == {"asset_classes": ["EQUITY"], "account_features": []}
    assert "accounts" not in profile and "fund_state" not in profile


def test_execution_mode_route_requires_confirmation_and_delegates(monkeypatch) -> None:
    class _Orchestrator:
        async def change_execution_mode(self, **kwargs):
            assert kwargs["profile_id"] == "projectx_topstep"
            assert kwargs["target_mode"] == "read_only"
            return {
                "profile_id": "projectx_topstep",
                "previous_execution_mode": "dry_run",
                "execution_mode": "read_only",
                "changed": True,
                "status": "completed",
                "operation_id": "bmode_test",
            }

    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    app = FastAPI()
    app.state.broker_switch_orchestrator = _Orchestrator()
    app.include_router(router)

    with TestClient(app) as client:
        rejected = client.post(
            "/runtime/broker-adapters/projectx_topstep/execution-mode",
            json={"execution_mode": "read_only", "confirm": False},
        )
        response = client.post(
            "/runtime/broker-adapters/projectx_topstep/execution-mode",
            json={"execution_mode": "read_only", "confirm": True},
        )

    assert rejected.status_code == 422
    assert rejected.json()["detail"]["code"] == "broker_execution_mode_confirmation_required"
    assert response.status_code == 200
    assert response.json()["execution_mode"] == "read_only"


def test_provider_mode_activation_uses_separate_exact_scope_operation(monkeypatch) -> None:
    calls = []

    class _Orchestrator:
        async def change_execution_mode(self, **kwargs):
            calls.append(kwargs)
            return {
                "profile_id": "projectx_topstep",
                "previous_execution_mode": "read_only",
                "execution_mode": "provider_api",
                "changed": True,
                "status": "completed",
                "operation_id": "bmode_provider",
            }

    monkeypatch.setenv("BROKER_ADAPTER_SWITCH_ENABLED", "true")
    app = FastAPI()
    app.state.broker_switch_orchestrator = _Orchestrator()
    app.include_router(router)

    with TestClient(app) as client:
        response = client.post(
            "/runtime/broker-adapters/projectx_topstep/provider-api/activate",
            json={
                "account": "TOPSTEP-123",
                "contract_id": "CON.F.US.MNQ.U26",
                "template_hash": "sha256:test",
                "quantity": 1,
                "local_device_id": "mac-mini-local-1",
                "confirm": True,
            },
        )

    assert response.status_code == 200
    assert calls[0]["target_mode"] == "provider_api"
    assert calls[0]["allow_provider_api"] is True
    assert calls[0]["provider_activation_confirmation"] == {
        "account": "TOPSTEP-123",
        "contractId": "CON.F.US.MNQ.U26",
        "templateHash": "sha256:test",
        "quantity": 1,
        "localDeviceId": "mac-mini-local-1",
        "confirm": True,
    }
