from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.routes import system as system_routes


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(system_routes.router)
    app.state.settings = SimpleNamespace(
        service_restart_timeout=1.0,
        ib_gateway_docker_container="ib-gateway",
        ib_gateway_docker_host=None,
        managed_services=[
            SimpleNamespace(
                name="api",
                docker_container="algo-trader-backend",
                docker_host=None,
            )
        ],
    )
    return app


def test_runtime_status_returns_200_when_docker_lookup_fails(monkeypatch) -> None:
    async def _raise_fetch(*, host: str, container_id: str, timeout: float):  # noqa: ARG001
        raise RuntimeError(f"docker unavailable for {container_id}")

    async def _probe(*, timeout: float):  # noqa: ARG001
        return None

    monkeypatch.setattr(system_routes, "_fetch_container_status", _raise_fetch)
    monkeypatch.setattr(system_routes, "_probe_ib_gateway", _probe)

    with TestClient(_build_app()) as client:
        response = client.get("/system/runtime/status")

    assert response.status_code == 200
    assert response.json() == {
        "app": {
            "container": "algo-trader-backend",
            "running": None,
            "exists": False,
            "status": "unknown",
        },
        "ib_gateway": {
            "container": "ib-gateway",
            "running": None,
            "exists": False,
            "status": "unknown",
        },
    }
