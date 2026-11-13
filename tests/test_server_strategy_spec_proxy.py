from __future__ import annotations

from types import SimpleNamespace
import pytest
import httpx
from fastapi import HTTPException

from starlette.requests import Request

from src.server.config import load_app_settings
from src.server.routes.strategy_spec import _filter_headers, _request_timeout, _requires_local_admin


def test_current_user_authorization_is_forwarded_to_reports() -> None:
    assert _filter_headers({"Authorization": "Bearer current-user", "Cookie": "ignored", "X-Request-ID": "r1"}) == {
        "Authorization": "Bearer current-user", "X-Request-ID": "r1",
    }


def _request(method: str, *, long_timeout: float = 60.0) -> Request:
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(strategy_spec_long_request_timeout=long_timeout)
        )
    )
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/specs/cloud/workflows/import",
            "query_string": b"",
            "headers": [],
            "app": app,
        }
    )


def test_cloud_workflow_import_uses_strategy_spec_long_timeout() -> None:
    request = _request("POST", long_timeout=75.0)

    assert _request_timeout(request, "/spec/cloud/workflows/import", 10.0) == 75.0


def test_strategy_spec_long_timeout_is_not_used_for_other_requests() -> None:
    request = _request("POST", long_timeout=75.0)

    assert _request_timeout(request, "/spec/packages", 10.0) == 10.0


def test_strategy_spec_long_timeout_never_shortens_default_timeout() -> None:
    request = _request("POST", long_timeout=5.0)

    assert _request_timeout(request, "/spec/cloud/workflows/import", 10.0) == 10.0


def test_strategy_spec_long_timeout_can_be_configured_from_environment() -> None:
    settings = load_app_settings(
        {
            "STRATEGY_SPEC_SERVICE_TIMEOUT": "12",
            "STRATEGY_SPEC_SERVICE_LONG_TIMEOUT": "90",
        }
    )

    assert settings.strategy_spec_request_timeout == 12.0
    assert settings.strategy_spec_long_request_timeout == 90.0


def test_local_admin_is_required_for_import_install_and_deployment_mutations() -> None:
    assert _requires_local_admin("PUT", "spec/llm/provider") is True
    assert _requires_local_admin("GET", "spec/llm/provider") is True
    assert _requires_local_admin("POST", "spec/cloud/workflows/import") is True
    assert _requires_local_admin("POST", "spec/packages/12/install-update") is True
    assert _requires_local_admin("POST", "spec/deployments") is True
    assert _requires_local_admin("POST", "spec/deployments/9/start") is True
    assert _requires_local_admin("GET", "spec/deployments/9") is False
    assert _requires_local_admin("POST", "spec/runtime/reports") is False


def test_historical_calculation_and_backfill_do_not_use_short_mutation_timeout():
    request = _request("POST", long_timeout=90)
    for action in ("calculate", "backfill"):
        assert _request_timeout(request, f"/spec/reports/v2/combinations/combo-id/{action}", 10) == 90
    assert _request_timeout(request, "/spec/reports/v2/combinations/compare", 10) == 90
    assert _request_timeout(request, "/spec/reports/v2/combinations/combo-id", 10) == 10
    assert _request_timeout(_request("GET"), "/spec/reports/v2/combinations/combo-id", 10) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,code", [(httpx.ReadTimeout(""), "STRATEGY_SPEC_UPSTREAM_TIMEOUT"),
    (httpx.ConnectError("private-upstream/credential-must-not-leak"), "STRATEGY_SPEC_UPSTREAM_UNAVAILABLE")])
async def test_transport_failure_has_unknown_outcome_and_no_internal_url(monkeypatch, failure, code):
    from src.server.routes import strategy_spec as module
    from unittest.mock import AsyncMock
    request = _request("POST")
    request.state.request_id = "public-request-id"
    monkeypatch.setattr(module, "require_service_license", lambda *a, **kw: None)
    monkeypatch.setattr(module, "require_runtime_entitlement", lambda *a, **kw: None)
    monkeypatch.setattr(module, "cloud_context_headers_from_request", lambda *a: {})
    monkeypatch.setattr(module, "_resolve_service_url", AsyncMock(return_value=("http://private-upstream", 10, None)))
    request._body = b"{}"
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def request(self, *args, **kwargs): raise failure
    monkeypatch.setattr(module.httpx, "AsyncClient", Client)
    with pytest.raises(HTTPException) as caught:
        await module._proxy_request(request, "spec/reports/v2/combinations/combo-id/calculate", SimpleNamespace(roles=("admin",)))
    assert caught.value.status_code == 503
    assert caught.value.detail["code"] == code
    assert caught.value.detail["outcome"] == "UNKNOWN"
    assert caught.value.detail["requestId"] == "public-request-id"
    assert "private-upstream" not in str(caught.value.detail)
