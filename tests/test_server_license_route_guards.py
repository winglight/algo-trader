from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from ati_shared_sdk.common.license_state import LocalLicenseManager
from tests.license_redis import make_license_manager
from src.server.routes import audit as audit_routes
from src.server.routes import account as account_routes
from src.server.routes import market as market_routes
from src.server.routes import orders as orders_routes
from src.server.routes import risk as risk_routes
from src.server.routes import strategy_spec as strategy_spec_routes
from src.server.license import is_service_licensed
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


@pytest.mark.parametrize("factory", [_manager_without_cloud_binding, _manager_with_expired_membership, _manager_without_services])
def test_local_services_do_not_read_or_renew_cloud_membership(tmp_path, monkeypatch, factory):
    manager = factory(tmp_path)
    request = _request_with_license_manager(manager)
    monkeypatch.setattr(LocalLicenseManager, "heartbeat_runtime_lease", lambda *_: pytest.fail("local route called Cloud"))
    monkeypatch.setattr(LocalLicenseManager, "load_state", lambda *_: pytest.fail("local availability read license state"))
    from src.server.license import require_runtime_entitlement, require_service_license
    for service in ("account", "orders", "risk", "market_data", "strategy_spec", "audit"):
        require_service_license(request, service)
    for entitlement in ("local_trading.reports.enabled", "local_trading.enabled", "local_trading.logs.enabled"):
        require_runtime_entitlement(request, entitlement)


def test_unknown_cloud_capability_is_never_granted_as_local():
    from src.server.license import require_runtime_entitlement
    with pytest.raises(HTTPException) as exc:
        require_runtime_entitlement(SimpleNamespace(), "studio.strategy_research_mcp.enabled")
    assert exc.value.status_code == 404
