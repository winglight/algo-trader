from __future__ import annotations

import sys
import os
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException, status
from fastapi.testclient import TestClient


os.environ.setdefault("CLOUD_GUEST_LOGIN_ENABLED", "1")
os.environ.setdefault("CLOUD_REGISTRY_BACKEND", "memory")
os.environ.setdefault("CLOUD_SERVICE_SHARED_SECRET", "")

CLOUD_BACKEND_SRC = Path(__file__).resolve().parents[1] / "cloud" / "backend" / "src"
if str(CLOUD_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(CLOUD_BACKEND_SRC))

from cloud_common.config import load_settings  # noqa: E402
from cloud_common.service_registry import ServiceRegistry  # noqa: E402
from cloud_gateway.application import create_app  # noqa: E402


class _FakeAsyncClient:
    calls: list[dict[str, Any]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        return httpx.Response(200, json={"items": [], "total": 0})

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        self.calls.append({"method": "POST", "url": url, "kwargs": kwargs})
        return httpx.Response(200, json={})


def test_strategy_studio_gateway_preserves_upstream_path(monkeypatch) -> None:
    monkeypatch.setenv("CLOUD_GUEST_LOGIN_ENABLED", "1")
    monkeypatch.setenv("CLOUD_REGISTRY_BACKEND", "memory")
    monkeypatch.setenv("CLOUD_SERVICE_SHARED_SECRET", "")
    settings = load_settings()
    ServiceRegistry(settings).register(
        "cloud-strategy-studio-service",
        "http://strategy-studio-service.test",
    )
    _FakeAsyncClient.calls = []
    monkeypatch.setattr("cloud_gateway.routes.proxy.httpx.AsyncClient", _FakeAsyncClient)

    async def _verified_principal(_request: Any) -> dict[str, Any]:
        return {
            "user": {"id": "user_cloud", "email": "user@example.com"},
            "tenant": {"id": "tenant_cloud", "name": "Tenant"},
            "roles": ["member"],
            "permissions": ["studio.access", "studio.workflow.read"],
            "entitlements": {"studio.enabled": True},
            "isAdmin": False,
            "sessionId": "session_cloud",
        }

    monkeypatch.setattr(
        "cloud_gateway.routes.proxy._verify_principal",
        _verified_principal,
    )

    app = create_app()
    app.state.settings = settings
    with TestClient(app) as client:
        response = client.get("/strategy-studio/workflows?limit=20")

    assert response.status_code == 200
    assert _FakeAsyncClient.calls
    upstream_call = _FakeAsyncClient.calls[0]
    assert upstream_call["method"] == "GET"
    assert upstream_call["url"] == "http://strategy-studio-service.test/strategy-studio/workflows"
    assert str(upstream_call["kwargs"]["params"]) == "limit=20"
    assert upstream_call["kwargs"]["headers"]["X-Cloud-User-Id"] == "user_cloud"
    assert upstream_call["kwargs"]["headers"]["X-Cloud-Tenant-Id"] == "tenant_cloud"


def test_strategy_studio_gateway_enforces_route_permission(monkeypatch) -> None:
    monkeypatch.setenv("CLOUD_GUEST_LOGIN_ENABLED", "1")
    monkeypatch.setenv("CLOUD_REGISTRY_BACKEND", "memory")
    monkeypatch.setenv("CLOUD_SERVICE_SHARED_SECRET", "")
    settings = load_settings()
    ServiceRegistry(settings).register(
        "cloud-strategy-studio-service",
        "http://strategy-studio-service.test",
    )
    _FakeAsyncClient.calls = []
    monkeypatch.setattr("cloud_gateway.routes.proxy.httpx.AsyncClient", _FakeAsyncClient)

    async def _verified_principal(_request: Any) -> dict[str, Any]:
        return {
            "user": {"id": "user_cloud", "email": "user@example.com"},
            "tenant": {"id": "tenant_cloud", "name": "Tenant"},
            "roles": ["member"],
            "permissions": ["studio.access", "studio.workflow.read"],
            "entitlements": {"studio.enabled": True},
            "isAdmin": False,
            "sessionId": "session_cloud",
        }

    monkeypatch.setattr("cloud_gateway.routes.proxy._verify_principal", _verified_principal)

    app = create_app()
    app.state.settings = settings
    with TestClient(app) as client:
        response = client.post("/strategy-studio/backtests/runs", json={})

    assert response.status_code == 403
    assert "studio.runtime.run" in response.text
    assert _FakeAsyncClient.calls == []


def test_strategy_studio_gateway_rejects_missing_session(monkeypatch) -> None:
    monkeypatch.setenv("CLOUD_GUEST_LOGIN_ENABLED", "1")
    monkeypatch.setenv("CLOUD_REGISTRY_BACKEND", "memory")
    monkeypatch.setenv("CLOUD_SERVICE_SHARED_SECRET", "")
    settings = load_settings()
    ServiceRegistry(settings).register(
        "cloud-strategy-studio-service",
        "http://strategy-studio-service.test",
    )
    _FakeAsyncClient.calls = []
    monkeypatch.setattr("cloud_gateway.routes.proxy.httpx.AsyncClient", _FakeAsyncClient)

    async def _missing_principal(_request: Any) -> dict[str, Any]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    monkeypatch.setattr("cloud_gateway.routes.proxy._verify_principal", _missing_principal)

    app = create_app()
    app.state.settings = settings
    with TestClient(app) as client:
        response = client.get("/strategy-studio/workflows?limit=20")

    assert response.status_code == 401
    assert _FakeAsyncClient.calls == []


def test_cloud_edge_configs_do_not_rewrite_strategy_studio_path() -> None:
    caddy = Path("cloud/docker/Caddyfile.vps").read_text(encoding="utf-8")
    nginx = Path("cloud/docker/nginx.frontend-studio.conf").read_text(encoding="utf-8")
    vite = Path("frontend-studio/vite.config.ts").read_text(encoding="utf-8")

    assert "path /strategy-studio" in caddy
    assert "path /strategy-studio/*" in caddy
    assert "reverse_proxy algo-trader-frontend:80" in caddy
    assert "reverse_proxy algo-trader-frontend:5173" not in caddy
    assert "path /auth" not in caddy
    assert "path /admin" not in caddy
    assert "path /public" not in caddy
    assert "path /notifications" not in caddy
    assert "path /studio" not in caddy
    assert "rewrite ^/strategy-studio" not in nginx
    assert "proxy_pass $cloud_gateway$request_uri;" in nginx
    assert 'location /strategy-studio/' in nginx
    assert 'proxy_set_header Upgrade $http_upgrade;' in nginx
    assert 'proxy_set_header Connection "upgrade";' in nginx
    assert "return url;" in vite
    assert "'/auth'" not in vite
    assert "'/studio'" not in vite
