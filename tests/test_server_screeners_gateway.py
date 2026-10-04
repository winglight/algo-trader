from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.license_state import LOCAL_LICENSE_REDIS_STATE_KEY
from src.server.config import AppSettings
from src.server.routes import screeners as screeners_routes
from src.server.routes import websocket as websocket_routes
from src.server.screeners import (
    ScreenerRuntimeSnapshot,
    ScreenerSummaryItem,
    ScreenersServiceClient,
)
from src.server.security import (
    AuthenticatedUser,
    create_access_token,
    get_current_user,
)
from src.server.websocket import WebSocketHub, _resolve_event_targets
from tests.license_redis import make_license_manager


@pytest.mark.parametrize("enabled", [True, False])
def test_member_screeners_deployment_flag_overrides_legacy_preview_flag(enabled: bool) -> None:
    from src.server.config import load_app_settings
    from src.screeners.settings import load_screeners_settings

    env = {
        "SCREENERS_ENABLED": str(enabled).lower(),
        "SCREENERS_ADMIN_PREVIEW_ENABLED": str(not enabled).lower(),
    }
    assert load_app_settings(env).screeners_admin_preview_enabled is enabled
    assert load_screeners_settings(env).admin_preview_enabled is enabled


class FakeScreenersClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def request(self, method, path, *, params, content, headers):
        self.calls.append((method, path, dict(headers)))
        return httpx.Response(
            200,
            json={"items": [{"id": "small-cap-hod"}]},
            request=httpx.Request(method, f"http://screeners{path}"),
        )

    async def runtime_snapshots(self):
        return [
            ScreenerRuntimeSnapshot(
                screenerId="small-cap-hod",
                runtime={"state": "RUNNING", "candidateCount": 4},
            )
        ]

    async def summary_items(self):
        return [
            ScreenerSummaryItem(
                definition={"id": "small-cap-hod", "name": "Small Cap HOD"},
                runtime={"state": "RUNNING", "summary": {"candidateCount": 4}},
            )
        ]


def _manager(*, admin: bool, service: bool, entitlement: bool):
    manager = make_license_manager("screeners-gateway")
    state = manager.load_state()
    now = datetime.now(timezone.utc)
    state.update(
        {
            "license_state": "active",
            "activation_required": False,
            "allowed_services": ["screeners"] if service else [],
            "runtime_lease": {
                "cloud_lease_id": "lease-screeners",
                "is_admin": admin,
                "user_id": "cloud-admin" if admin else "cloud-member",
                "tenant_id": "tenant-1",
                "entitlements": {
                    "local_trading.screeners.enabled": entitlement,
                },
                "expires_at": (now + timedelta(hours=1)).isoformat(),
                "offline_hard_deadline_at": (now + timedelta(hours=2)).isoformat(),
            },
        }
    )
    manager.save_state(state)
    return manager


def _app(*, enabled: bool, admin: bool, service: bool, entitlement: bool):
    app = FastAPI()
    app.state.settings = AppSettings(screeners_admin_preview_enabled=enabled)
    app.state.license_manager = _manager(
        admin=admin, service=service, entitlement=entitlement
    )
    fake = FakeScreenersClient()
    app.state.screeners_client = fake
    app.include_router(screeners_routes.router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        username="local-admin",
        roles=("admin",),
        issued_at=datetime.now(timezone.utc),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    return app, fake


@pytest.mark.parametrize(
    ("enabled", "admin", "service", "entitlement", "expected"),
    [
        (False, True, True, True, 404),
        (True, False, True, True, 200),
        (True, True, False, True, 403),
        (True, False, False, True, 403),
        (True, False, True, False, 403),
        (True, True, True, False, 403),
        (True, True, True, True, 200),
    ],
)
def test_screeners_gateway_enforces_membership_grants(
    enabled: bool,
    admin: bool,
    service: bool,
    entitlement: bool,
    expected: int,
) -> None:
    app, fake = _app(
        enabled=enabled,
        admin=admin,
        service=service,
        entitlement=entitlement,
    )
    with TestClient(app) as client:
        response = client.get("/screeners/definitions")
    assert response.status_code == expected
    if expected == 200:
        assert fake.calls[0][1] == "/screeners/definitions"
        assert fake.calls[0][2]["X-Actor-ID"] == ("cloud-admin" if admin else "cloud-member")
    else:
        assert fake.calls == []


def test_screeners_client_has_no_static_service_fallback() -> None:
    async def missing() -> None:
        return None

    client = ScreenersServiceClient(base_url_resolver=missing)
    with pytest.raises(RuntimeError, match="not registered"):
        import asyncio

        asyncio.run(client.request("GET", "/screeners/definitions"))


def test_screeners_dashboard_summary_is_one_gated_browser_request() -> None:
    app, fake = _app(enabled=True, admin=True, service=True, entitlement=True)
    with TestClient(app) as client:
        response = client.get("/screeners/summary")
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "definition": {"id": "small-cap-hod", "name": "Small Cap HOD"},
                "runtime": {
                    "state": "RUNNING",
                    "summary": {"candidateCount": 4},
                },
            }
        ]
    }
    assert fake.calls == []


def test_screeners_client_summary_keeps_draft_without_runtime() -> None:
    async def resolve() -> str:
        return "http://screeners"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/screeners/definitions":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "screener_id": "draft-screener",
                            "name": "Draft Screener",
                            "adapterBinding": {"provider": "ib"},
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"detail": {"code": "not_found"}})

    client = ScreenersServiceClient(
        base_url_resolver=resolve,
        transport=httpx.MockTransport(handler),
    )
    import asyncio

    items = asyncio.run(client.summary_items())
    assert len(items) == 1
    assert items[0].definition["id"] == "draft-screener"
    assert items[0].runtime is None


def test_screeners_runtime_channel_pattern_maps_to_stable_websocket_topic() -> None:
    targets = _resolve_event_targets(
        "screeners:runtime:small-cap-hod:events",
        "screeners:runtime:small-cap-hod:events",
        {"screeners:runtime:*:events": "screener.runtime.event"},
    )
    assert targets == ("screener.runtime.event",)


def test_screeners_preview_channel_pattern_maps_to_stable_websocket_topic() -> None:
    targets = _resolve_event_targets(
        "screeners:preview:preview-1:events",
        "screeners:preview:preview-1:events",
        {"screeners:preview:*:events": "screener.preview.event"},
    )
    assert targets == ("screener.preview.event",)


@pytest.mark.parametrize("license_state", ["revoked", "expired_hard"])
def test_inactive_runtime_cannot_reuse_cached_admin_role(license_state: str) -> None:
    app, _ = _app(enabled=True, admin=True, service=True, entitlement=True)
    manager = app.state.license_manager
    state = manager.load_state()
    state["license_state"] = license_state
    manager.redis_client.values[LOCAL_LICENSE_REDIS_STATE_KEY] = json.dumps(state)
    manager._cached_state = None
    with TestClient(app) as client:
        response = client.get("/screeners/definitions")
    assert response.status_code == 403


@pytest.mark.parametrize("admin,entitlement", [(False, True), (True, True), (False, False), (True, False)])
def test_screeners_websocket_subscription_uses_same_membership_gate(admin: bool, entitlement: bool) -> None:
    settings = AppSettings(
        jwt_secret="screeners-ws-test",
        screeners_admin_preview_enabled=True,
    )
    app = FastAPI()
    app.state.settings = settings
    app.state.license_manager = _manager(
        admin=admin,
        service=True,
        entitlement=entitlement,
    )
    app.state.websocket_hub = WebSocketHub(
        allowed_topics={
            *settings.websocket_channels,
            *(mapping.target for mapping in settings.websocket_channel_mappings),
        }
    )
    app.state.screeners_client = FakeScreenersClient()
    app.include_router(websocket_routes.router)
    token = create_access_token(
        "local-admin",
        secret=settings.jwt_secret,
        expire_minutes=5,
        roles=("admin",),
    )

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/events?token={token}") as websocket:
            assert websocket.receive_json()["type"] == "welcome"
            websocket.send_json(
                {
                    "action": "subscribe",
                    "topics": [
                        "screener.runtime.summary",
                        "screener.preview.event",
                    ],
                }
            )
            response = websocket.receive_json()
            if not entitlement:
                assert response["type"] == "error"
                assert response["code"] == "screeners_access_forbidden"
            else:
                assert response == {
                    "type": "ack",
                    "action": "subscribe",
                    "topics": [
                        "screener.runtime.summary",
                        "screener.preview.event",
                    ],
                }
                snapshot = websocket.receive_json()
                assert snapshot["event"] == "screener.runtime.summary"
                assert snapshot["payload"]["snapshot"] is True
                assert snapshot["payload"]["screenerId"] == "small-cap-hod"
