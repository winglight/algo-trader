from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.routes.trade_logs import _extract_identity_headers
from src.server.routes.trade_logs import router as trade_logs_router
from src.server.security import AuthenticatedUser
from src.server.security import get_current_user


def _user(username: str) -> AuthenticatedUser:
    now = datetime.now(timezone.utc)
    return AuthenticatedUser(
        username=username,
        roles=(),
        issued_at=now,
        expires_at=now + timedelta(hours=1),
    )


def test_extract_identity_headers_falls_back_to_authenticated_username() -> None:
    request = SimpleNamespace(headers={})
    headers = _extract_identity_headers(request, _user("alice"))
    assert headers["X-User-Id"] == "alice"


def test_extract_identity_headers_hashes_non_ascii_username_for_header_safety() -> None:
    request = SimpleNamespace(headers={})
    headers = _extract_identity_headers(request, _user("测试用户"))
    assert headers["X-User-Id"].isdigit()
    assert headers["X-User-Id"]


class _FakeOrdersClient:
    def __init__(self) -> None:
        self.last_headers: dict[str, str] | None = None

    async def list_trade_logs(self, *, params=None, headers=None):
        del params
        self.last_headers = dict(headers or {})
        return []

    async def create_trade_log(self, payload, *, params=None, headers=None):
        del params
        self.last_headers = dict(headers or {})
        return dict(payload)


def test_trade_logs_proxy_injects_fallback_identity_header_when_missing() -> None:
    app = FastAPI()
    app.include_router(trade_logs_router)
    fake_client = _FakeOrdersClient()
    app.state.orders_client = fake_client
    app.dependency_overrides[get_current_user] = lambda: _user("alice")
    client = TestClient(app)

    response = client.get("/trade_logs?start=2026-03-01&end=2026-03-31")
    assert response.status_code == 200
    assert fake_client.last_headers is not None
    assert fake_client.last_headers.get("X-User-Id") == "alice"


def test_trade_logs_proxy_create_uses_fallback_identity_header_when_missing() -> None:
    app = FastAPI()
    app.include_router(trade_logs_router)
    fake_client = _FakeOrdersClient()
    app.state.orders_client = fake_client
    app.dependency_overrides[get_current_user] = lambda: _user("alice")
    client = TestClient(app)

    response = client.post(
        "/trade_logs",
        json={
            "date": "2026-03-15",
            "type": "daily",
            "overall_feeling": "ok",
        },
    )
    assert response.status_code == 201
    assert fake_client.last_headers is not None
    assert fake_client.last_headers.get("X-User-Id") == "alice"
