from __future__ import annotations

import asyncio

from starlette.requests import Request

from src.audit_service import api as audit_api
from src.audit_service.application import create_app


def _request() -> Request:
    app = create_app()
    app.state.audit_api_service_url = "http://api.test"
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/audit/tools/run",
            "headers": [],
            "app": app,
        }
    )


def test_services_healthz_check_accepts_degraded_health_and_service_specific_paths(
    monkeypatch,
) -> None:
    services_payload = {
        "services": [
            {
                "name": "api",
                "healthy": True,
                "status": "online",
                "health_url": "http://api.test/healthz",
            },
            {
                "name": "account",
                "healthy": True,
                "status": "online",
                "health_url": "http://account.test:8100/healthz",
            },
            {
                "name": "market-data",
                "healthy": True,
                "status": "online",
                "health_url": "http://market.test:8102/healthz",
            },
            {
                "name": "audit",
                "healthy": True,
                "status": "online",
                "health_url": "http://audit.test:8109/healthz",
            },
        ]
    }

    def _fake_fetch_json_request(
        url: str,
        *,
        timeout_seconds: float,
        method: str = "GET",
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        assert timeout_seconds > 0
        assert method == "GET"
        assert payload is None
        assert headers == {}
        if url == "http://api.test/services":
            return services_payload
        raise AssertionError(f"unexpected object url: {url}")

    def _fake_fetch_json_request_value(
        url: str,
        *,
        timeout_seconds: float,
        method: str = "GET",
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> object:
        assert timeout_seconds > 0
        assert method == "GET"
        assert payload is None
        assert headers == {}
        responses: dict[str, object] = {
            "http://api.test/healthz": {"status": "degraded"},
            "http://api.test/strategies?limit=1": {"strategies": []},
            "http://account.test:8100/healthz": {"status": "degraded"},
            "http://account.test:8100/positions": {"positions": []},
            "http://market.test:8102/healthz": {"status": "degraded"},
            "http://market.test:8102/market/subscription": [],
            "http://audit.test:8109/healthz": {"status": "degraded"},
            "http://audit.test:8109/audit/funnel": {"routes": [], "generated_at": None},
        }
        try:
            return responses[url]
        except KeyError as exc:
            raise AssertionError(f"unexpected value url: {url}") from exc

    monkeypatch.setattr(audit_api, "_fetch_json_request", _fake_fetch_json_request)
    monkeypatch.setattr(audit_api, "_fetch_json_request_value", _fake_fetch_json_request_value)

    success, _summary, _output, details = asyncio.run(
        audit_api._run_services_healthz_check(_request(), {})
    )

    assert success is True
    assert details["findings"] == []


def test_services_healthz_check_forwards_auth_and_checks_strategy_spec(monkeypatch) -> None:
    app = create_app()
    app.state.audit_api_service_url = "http://api.test"
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/audit/tools/run",
            "headers": [(b"authorization", b"Bearer user-token")],
            "app": app,
        }
    )
    services_payload = {
        "services": [
            {
                "name": "strategy-spec",
                "healthy": True,
                "status": "online",
                "health_url": "http://spec.test:8114/healthz",
            },
            {
                "name": "news-service",
                "healthy": False,
                "status": "offline",
                "health_url": "http://news.test:8107/healthz",
            },
        ]
    }

    def _fake_fetch_json_request(
        url: str,
        *,
        timeout_seconds: float,
        method: str = "GET",
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        assert headers == {"Authorization": "Bearer user-token"}
        if url == "http://api.test/services":
            return services_payload
        raise AssertionError(f"unexpected object url: {url}")

    def _fake_fetch_json_request_value(
        url: str,
        *,
        timeout_seconds: float,
        method: str = "GET",
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> object:
        assert headers == {"Authorization": "Bearer user-token"}
        responses: dict[str, object] = {
            "http://spec.test:8114/healthz": {"status": "ok"},
            "http://spec.test:8114/service-info": {"service": "strategy-spec-service"},
            "http://spec.test:8114/spec/runtime/summary": {"activeDeploymentCount": 1},
            "http://spec.test:8114/spec/deployments": {"items": []},
        }
        try:
            return responses[url]
        except KeyError as exc:
            raise AssertionError(f"unexpected value url: {url}") from exc

    monkeypatch.setattr(audit_api, "_fetch_json_request", _fake_fetch_json_request)
    monkeypatch.setattr(audit_api, "_fetch_json_request_value", _fake_fetch_json_request_value)

    success, _summary, output, details = asyncio.run(
        audit_api._run_services_healthz_check(request, {})
    )

    assert success is True
    assert details["findings"] == []
    assert any("news-service ignored" in line for line in output)
