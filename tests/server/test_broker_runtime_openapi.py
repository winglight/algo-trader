from __future__ import annotations

from fastapi import FastAPI

from src.server.routes.broker_runtime import router


def test_broker_runtime_openapi_has_typed_control_plane_contract() -> None:
    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()

    expected = {
        "/runtime/broker-adapters": {"get": "BrokerRuntimeResponse"},
        "/runtime/broker-adapters/{adapter_id}/validate": {
            "post": "BrokerTargetValidationResponse"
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
            success_code = "202" if path.endswith("/activate") else "200"
            response_schema = operation["responses"][success_code]["content"][
                "application/json"
            ]["schema"]
            assert response_schema["$ref"].endswith(f"/{model_name}")
