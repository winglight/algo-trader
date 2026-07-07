from __future__ import annotations

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agents_service.config import load_agents_service_settings
from src.server.config import AppSettings
from src.server.routes.agents import router as agents_router


class _FakeAsyncClient:
    calls: list[dict[str, object]] = []

    def __init__(self, *, base_url: str, timeout: float) -> None:
        self.base_url = base_url
        self.timeout = timeout

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        self.calls.append(
            {
                "method": method,
                "path": path,
                "base_url": self.base_url,
                "kwargs": kwargs,
            }
        )
        return httpx.Response(200, json={"run": {"runId": "run_guest"}})


def _build_app() -> FastAPI:
    app = FastAPI()
    app.state.settings = AppSettings(agents_service_url="http://agents-service:8113")
    app.include_router(agents_router)
    return app


def test_agents_proxy_allows_unauthenticated_action(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    monkeypatch.setattr("src.server.routes.agents.httpx.AsyncClient", _FakeAsyncClient)

    with TestClient(_build_app()) as client:
        response = client.post("/agents/chat/sessions/session-1/actions/generate")

    assert response.status_code == 200
    assert response.json() == {"run": {"runId": "run_guest"}}
    assert len(_FakeAsyncClient.calls) == 1
    call = _FakeAsyncClient.calls[0]
    assert call["method"] == "POST"
    assert call["path"] == "/agents/chat/sessions/session-1/actions/generate"
    assert call["base_url"] == "http://agents-service:8113"
    kwargs = call["kwargs"]
    assert isinstance(kwargs, dict)
    assert str(kwargs["params"]) == ""
    assert kwargs["content"] == b""
    assert kwargs["headers"] == {"accept": "*/*"}


def test_agents_service_guest_access_env_defaults_to_enabled() -> None:
    assert load_agents_service_settings(env={}).guest_access_enabled is True
    assert (
        load_agents_service_settings(env={"AGENTS_GUEST_ACCESS_ENABLED": "false"}).guest_access_enabled
        is False
    )


def test_agents_service_uses_cloud_service_registry_by_default() -> None:
    assert load_agents_service_settings(env={}).service_registry_key == "cloud:services:registry"
