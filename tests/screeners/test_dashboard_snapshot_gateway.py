"""The recovery path inherits the real gateway's auth and membership gates."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.http_security import AuthenticatedUser
from ati_shared_sdk.common.license_state import LocalLicenseManager
from src.server.license import screeners_access_allowed
from src.server.routes.screeners import router


class MemoryLicense(LocalLicenseManager):
    # Do not load any local credentials, lease files, or network services.
    def __init__(self, *, lease=True, service=True, entitlement=True):
        self.service = service
        self.state = {"runtime_lease": {
            "user_id": "fixture-actor",
            "entitlements": {"local_trading.screeners.enabled": entitlement},
        }} if lease else {}

    def snapshot(self):
        return self.state

    def is_service_allowed(self, service_name):
        assert service_name == "screeners"
        return self.service


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated,preview,lease,service,entitlement,status", [
    (False, True, True, True, True, 401),
    (True, False, True, True, True, 404),
    (True, True, False, True, True, 200),
    (True, True, True, False, True, 200),
    (True, True, True, True, False, 200),
    (True, True, True, True, True, 200),
])
async def test_dashboard_recovery_inherits_current_auth_and_local_feature_policy(
    authenticated, preview, lease, service, entitlement, status,
):
    app = FastAPI()
    app.state.auth_optional = False
    app.state.settings = SimpleNamespace(screeners_admin_preview_enabled=preview)
    app.state.license_manager = MemoryLicense(lease=lease, service=service, entitlement=entitlement)
    upstream = AsyncMock(return_value=httpx.Response(200, json={"fixture": "snapshot"}))
    app.state.screeners_client = SimpleNamespace(request=upstream)

    @app.middleware("http")
    async def fixture_principal(request, call_next):
        if authenticated:
            now = datetime.now(timezone.utc)
            request.state.user = AuthenticatedUser("fixture-browser", ("user",), now, now + timedelta(minutes=1))
        return await call_next(request)

    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/screeners/definitions/test-a/runtime/dashboard",
            headers={"X-Actor-ID": "untrusted-actor", "X-ATI-Actor": "untrusted-actor"},
        )
    assert response.status_code == status
    assert screeners_access_allowed(app) is preview
    if status != 200:
        upstream.assert_not_awaited()
    else:
        upstream.assert_awaited_once()
        assert upstream.call_args.args == ("GET", "/screeners/definitions/test-a/runtime/dashboard")
        headers = upstream.call_args.kwargs["headers"]
        assert headers["X-Actor-ID"] == headers["X-ATI-Actor"] == ("fixture-actor" if lease else "fixture-browser")
        assert "untrusted-actor" not in headers.values()
        assert response.json() == {"fixture": "snapshot"}
