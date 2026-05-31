from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.common.license_state import LocalLicenseManager
from src.server.routes import agents as agents_routes
from src.server.routes import audit as audit_routes
from src.server.routes import llm as llm_routes
from src.server.routes import simulation as simulation_routes
from src.server.routes import strategy_spec as strategy_spec_routes
from src.server.routes import strategy_studio as strategy_studio_routes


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
    manager = LocalLicenseManager(tmp_path / "license_state.json")
    state = manager.load_state()
    state["license_state"] = "active"
    state["allowed_services"] = []
    state["runtime_lease"] = {
        "expires_at": "2026-06-08T00:00:00+00:00",
        "offline_hard_deadline_at": "2026-06-08T00:00:00+00:00",
    }
    manager.save_state(state)
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "path", "expected_detail"),
    [
        (agents_routes._proxy_request, "agents", "agents feature_not_licensed"),
        (audit_routes._proxy_request, "events", "audit feature_not_licensed"),
        (llm_routes._proxy_request, "", "agents feature_not_licensed"),
        (strategy_spec_routes._proxy_request, "spec/packages", "strategy spec feature_not_licensed"),
        (strategy_studio_routes._proxy_request, "strategy-studio/workspace", "studio feature_not_licensed"),
    ],
)
async def test_proxy_routes_require_local_license(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    route,
    path: str,
    expected_detail: str,
) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    request = _request_with_license_manager(_manager_without_services(tmp_path))

    with pytest.raises(HTTPException) as exc_info:
        await route(request, path)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == expected_detail


def test_simulation_client_requires_local_license(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATI_ENABLE_LOCAL_LICENSE", "1")
    request = _request_with_license_manager(_manager_without_services(tmp_path))

    with pytest.raises(HTTPException) as exc_info:
        simulation_routes._get_simulation_client(request)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "simulation feature_not_licensed"
