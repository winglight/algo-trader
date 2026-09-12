from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.middleware import AuthMiddleware
from src.server.routes import auth
from src.server.security import create_access_token
from ati_shared_sdk.common import user_preferences


class _FakeWebSocketHub:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict, str]] = []

    async def broadcast_to_user(
        self, event_type: str, payload: dict, *, username: str
    ) -> None:
        self.events.append((event_type, payload, username))


def _build_app(secret: str) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthMiddleware, secret=secret, exempt_paths=("/api/login",))
    app.include_router(auth.router)
    app.include_router(auth.compat_router)
    return app


def test_auth_preferences_persist_language(monkeypatch, tmp_path) -> None:
    preferences_path = tmp_path / "user_preferences.json"
    monkeypatch.setenv("USER_PREFERENCES_PATH", str(preferences_path))
    monkeypatch.setattr(user_preferences, "_REPOSITORY", None)

    secret = "test-secret"
    token = create_access_token("admin", secret=secret, expire_minutes=30, roles=("admin",))
    app = _build_app(secret)
    hub = _FakeWebSocketHub()
    app.state.websocket_hub = hub

    with TestClient(app) as client:
        initial = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert initial.status_code == 200
        assert initial.json()["language"] is None

        update = client.put(
            "/api/auth/preferences",
            json={"language": "zh"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert update.status_code == 200
        assert update.json()["language"] == "zh"

        current = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert current.status_code == 200
        assert current.json()["language"] == "zh"

    assert preferences_path.exists()
    assert hub.events == [
        (
            "auth.current",
            update.json(),
            "admin",
        )
    ]
