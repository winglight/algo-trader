from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from ati_shared_sdk.common.license_state import LocalLicenseManager
from tests.license_redis import make_license_manager
from src.server.routes import agents as agents_routes
from src.server.routes import audit as audit_routes
from src.server.routes import account as account_routes
from src.server.routes import llm as llm_routes
from src.server.routes import market as market_routes
from src.server.routes import orders as orders_routes
from src.server.routes import risk as risk_routes
from src.server.routes import simulation as simulation_routes
from src.server.routes import strategy as strategy_routes
from src.server.routes import strategy_spec as strategy_spec_routes
from src.server.routes import strategy_studio as strategy_studio_routes
from src.server.license import is_service_licensed
from src.server.middleware import LocalFeatureEntitlementMiddleware, MembershipAccessMiddleware
from src.server.security import AuthenticatedUser


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("", "/spec/packages"),
        ("spec", "/spec/packages"),
        ("specs", "/spec/packages"),
        ("packages", "/spec/packages"),
        ("spec/packages", "/spec/packages"),
        ("specs/packages", "/spec/packages"),
        ("runtime/evaluation/settings", "/spec/runtime/evaluation/settings"),
        ("spec/runtime/evaluation/settings", "/spec/runtime/evaluation/settings"),
        ("/spec/runtime/evaluation/reports/generate/", "/spec/runtime/evaluation/reports/generate"),
    ],
)
def test_strategy_spec_proxy_normalizes_plural_spec_paths(path: str, expected: str) -> None:
    assert strategy_spec_routes._strategy_spec_upstream_path(path) == expected


def test_strategy_spec_provider_test_timeout_honors_provider_timeout() -> None:
    request = SimpleNamespace(
        method="POST",
        app=SimpleNamespace(
            state=SimpleNamespace(strategy_spec_long_request_timeout=60.0)
        ),
    )

    timeout = strategy_spec_routes._request_timeout(
        request,
        "/spec/llm/provider/test",
        10.0,
        b'{"timeoutSeconds":120}',
    )

    assert timeout == 125.0


def _request_with_license_manager(manager: LocalLicenseManager, method: str = "GET") -> Request:
    app = SimpleNamespace(state=SimpleNamespace(license_manager=manager))
    scope = {
        "type": "http",
        "method": method,
        "path": "/protected",
        "query_string": b"",
        "headers": [],
        "app": app,
    }
    body_sent = False

    async def _receive() -> dict[str, object]:
        nonlocal body_sent
        if body_sent:
            return {"type": "http.disconnect"}
        body_sent = True
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, _receive)


def _manager_without_services(tmp_path) -> LocalLicenseManager:
    manager = make_license_manager(str(tmp_path))
    state = manager.load_state()
    state["license_state"] = "active"
    state["allowed_services"] = []
    now = datetime.now(timezone.utc)
    state["runtime_lease"] = {
        "expires_at": (now + timedelta(hours=6)).isoformat(),
        "offline_hard_deadline_at": (now + timedelta(days=7)).isoformat(),
    }
    manager.save_state(state)
    return manager


def _manager_with_expired_membership(tmp_path) -> LocalLicenseManager:
    manager = make_license_manager(str(tmp_path))
    state = manager.load_state()
    state.update({
        "license_state": "expired_hard",
        "activation_required": True,
        "allowed_services": [],
        "environment_id": "env_expired",
        "runtime_lease": {
            "cloud_lease_id": "lease_expired",
            "expires_at": "2020-01-01T00:00:00+00:00",
            "offline_hard_deadline_at": "2020-01-02T00:00:00+00:00",
        },
        "subscription": {
            **dict(state.get("subscription") or {}),
            "status": "inactive",
            "trial_ends_at": None,
        },
    })
    manager.save_state(state)
    return manager


def _manager_without_cloud_binding(tmp_path) -> LocalLicenseManager:
    manager = make_license_manager(str(tmp_path))
    state = manager.load_state()
    state.update({
        "license_state": "unbound",
        "activation_required": True,
        "allowed_services": [],
        "environment_id": None,
        "runtime_lease": None,
        "cloud_unbound_at": datetime.now(timezone.utc).isoformat(),
        "cloud_authorization": {"enabled": False},
    })
    manager.save_state(state)
    return manager


def test_membership_middleware_returns_one_expired_code_for_business_routes(tmp_path) -> None:
    app = FastAPI()
    app.state.license_manager = _manager_with_expired_membership(tmp_path)
    app.add_middleware(MembershipAccessMiddleware)

    @app.get("/orders")
    async def protected_route() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        response = client.get("/orders")

    assert response.status_code == 403
    assert response.json()["code"] == "cloud_membership_expired"
    assert response.json()["detail"]["code"] == "cloud_membership_expired"
    assert response.json()["detail"]["onboardingReason"] == "membership_expired"


def test_membership_middleware_returns_binding_code_before_membership_purchase(tmp_path) -> None:
    app = FastAPI()
    app.state.license_manager = _manager_without_cloud_binding(tmp_path)
    app.add_middleware(MembershipAccessMiddleware)

    @app.get("/orders")
    async def protected_route() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        response = client.get("/orders")

    assert response.status_code == 403
    assert response.json()["code"] == "cloud_binding_required"
    assert response.json()["detail"]["code"] == "cloud_binding_required"
    assert response.json()["detail"]["onboardingReason"] == "cloud_membership_unbound"


def test_membership_middleware_keeps_onboarding_and_binding_routes_available(tmp_path) -> None:
    app = FastAPI()
    app.state.license_manager = _manager_with_expired_membership(tmp_path)
    app.add_middleware(MembershipAccessMiddleware)

    @app.post("/api/license/cloud/bind-request")
    async def recovery_route() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        response = client.post("/api/license/cloud/bind-request")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.parametrize(
    ("path", "entitlement"),
    [
        ("/api/risk/exit/evaluate", "local_trading.exit_rules.enabled"),
        ("/api/system/logs", "local_trading.logs.enabled"),
        ("/api/specs/packages", "local_trading.spec_runtime.enabled"),
        ("/api/spec/runtime/evaluation/reports/generate", "local_trading.reports.enabled"),
        ("/api/spec/runtime/evaluation/settings", "local_trading.reports.enabled"),
        ("/api/spec/runtime/report-catalog", "local_trading.reports.enabled"),
    ],
)
def test_local_feature_middleware_enforces_backing_api_entitlements(
    path: str,
    entitlement: str,
) -> None:
    app = FastAPI()
    runtime_lease = {
        "tenant_id": "tenant_member",
        "user_id": "user_member",
        "entitlements": {},
    }
    app.state.license_manager = SimpleNamespace(snapshot=lambda: {"runtime_lease": runtime_lease})
    app.add_middleware(LocalFeatureEntitlementMiddleware)

    @app.get("/{route:path}")
    async def protected_route(route: str) -> dict[str, str]:
        return {"route": route}

    with TestClient(app) as client:
        denied = client.get(path)
        runtime_lease["entitlements"][entitlement] = True
        allowed = client.get(path)

    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "cloud_subscription_upgrade_required"
    assert denied.json()["detail"]["entitlement"] == entitlement
    assert allowed.status_code == 200


def test_local_feature_middleware_keeps_cloud_admin_access() -> None:
    app = FastAPI()
    app.state.license_manager = SimpleNamespace(
        snapshot=lambda: {
            "runtime_lease": {
                "is_admin": True,
                "entitlements": {},
            }
        }
    )
    app.add_middleware(LocalFeatureEntitlementMiddleware)

    @app.get("/system/logs")
    async def logs_route() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        response = client.get("/system/logs")

    assert response.status_code == 200


def test_license_gate_refreshes_cloud_runtime_lease_before_denying(tmp_path, monkeypatch) -> None:
    manager = _manager_without_services(tmp_path)
    state = manager.load_state()
    state["cloud_authorization"] = {
        "enabled": True,
        "gateway_url": "https://ati-gateway.broyustudio.com",
        "environment_id": "env_cloud",
        "runtime_lease_id": "lease_cloud",
        "runtime_access_token": "runtime-token",
    }
    manager.save_state(state)
    request = _request_with_license_manager(manager)

    def _heartbeat_runtime_lease(self: LocalLicenseManager) -> dict[str, object]:
        refreshed = self.load_state()
        refreshed["allowed_services"] = ["strategy_spec"]
        return self.save_state(refreshed)

    monkeypatch.setattr(LocalLicenseManager, "heartbeat_runtime_lease", _heartbeat_runtime_lease)

    assert is_service_licensed(request, "strategy_spec") is True


def _test_user() -> AuthenticatedUser:
    now = datetime.now(timezone.utc)
    return AuthenticatedUser(
        username="tester",
        roles=(),
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "path"),
    [
        (agents_routes._proxy_request, "agents"),
        (audit_routes._proxy_request, "events"),
        (llm_routes._proxy_request, ""),
        (strategy_spec_routes._proxy_request, "spec/packages"),
        (strategy_studio_routes._proxy_request, "strategy-studio/context"),
    ],
)
async def test_proxy_routes_require_local_license(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    route,
    path: str,
) -> None:
    request = _request_with_license_manager(_manager_without_services(tmp_path))

    with pytest.raises(HTTPException) as exc_info:
        if route is llm_routes._proxy_request:
            await route(request, path, _test_user())
        else:
            await route(request, path)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "cloud_subscription_upgrade_required"


def test_simulation_client_requires_local_license(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request_with_license_manager(_manager_without_services(tmp_path))

    with pytest.raises(HTTPException) as exc_info:
        simulation_routes._get_simulation_client(request)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "cloud_subscription_upgrade_required"
    assert exc_info.value.detail["requiredPlan"] == "pro"


@pytest.mark.asyncio
async def test_account_routes_require_local_license(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request_with_license_manager(_manager_without_services(tmp_path))

    with pytest.raises(HTTPException) as exc_info:
        await account_routes._get_account_client(request)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "cloud_subscription_upgrade_required"
    assert exc_info.value.detail["requiredPlan"] == "research"


@pytest.mark.parametrize(
    "getter",
    [
        orders_routes._get_orders_client,
        market_routes._get_market_client,
        risk_routes._get_risk_client,
        strategy_routes._get_strategy_client,
    ],
)
def test_core_trading_service_clients_require_local_license(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    getter,
) -> None:
    request = _request_with_license_manager(_manager_without_services(tmp_path))

    with pytest.raises(HTTPException) as exc_info:
        getter(request)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "cloud_subscription_upgrade_required"
    assert exc_info.value.detail["requiredPlan"] == "research"
