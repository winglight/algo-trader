from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from src.server.routes import audit as audit_routes


def _build_request(method: str = "GET") -> Request:
    app = SimpleNamespace(state=SimpleNamespace())
    scope = {
        "type": "http",
        "method": method,
        "path": "/audit/events",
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

    request = Request(scope, _receive)
    request.state.request_id = "req-1"
    return request


@pytest.mark.asyncio
async def test_proxy_request_uses_retry_for_get(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _build_request("GET")
    captured: dict[str, object] = {}

    class _Client:
        async def request(self, method: str, path: str, **kwargs) -> httpx.Response:
            captured["method"] = method
            captured["path"] = path
            captured["headers"] = kwargs.get("headers") or {}
            return httpx.Response(
                200,
                json={"ok": True},
                headers={"content-type": "application/json"},
            )

    async def _resolve(_: Request) -> tuple[str | None, float, str | None]:
        return "http://audit.test", 5.0, None

    async def _client(_: Request, *, base_url: str, timeout: float) -> _Client:
        assert base_url == "http://audit.test"
        assert timeout == 5.0
        return _Client()

    async def _retry(
        *,
        send_request,
        refresh_base_url,
        retry_attempts: int,
        retry_backoff: float,
        retry_max_backoff: float,
        retryable=(httpx.RequestError,),
    ):
        captured["retry_attempts"] = retry_attempts
        return await send_request()

    monkeypatch.setattr(audit_routes, "_resolve_audit_service_url", _resolve)
    monkeypatch.setattr(audit_routes, "_get_proxy_client", _client)
    monkeypatch.setattr(audit_routes, "request_with_retry", _retry)

    response = await audit_routes._proxy_request(request, "events")

    assert response.status_code == 200
    assert captured["retry_attempts"] == 2
    assert captured["method"] == "GET"
    assert captured["path"] == "/audit/events"
    assert isinstance(captured["headers"], dict)
    assert captured["headers"].get("X-Request-ID") == "req-1"


@pytest.mark.asyncio
async def test_proxy_request_does_not_retry_for_post(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _build_request("POST")
    captured: dict[str, object] = {}

    class _Client:
        async def request(self, method: str, path: str, **kwargs) -> httpx.Response:
            captured["method"] = method
            captured["path"] = path
            return httpx.Response(
                200,
                json={"ok": True},
                headers={"content-type": "application/json"},
            )

    async def _resolve(_: Request) -> tuple[str | None, float, str | None]:
        return "http://audit.test", 5.0, None

    async def _client(_: Request, *, base_url: str, timeout: float) -> _Client:
        return _Client()

    async def _retry(
        *,
        send_request,
        refresh_base_url,
        retry_attempts: int,
        retry_backoff: float,
        retry_max_backoff: float,
        retryable=(httpx.RequestError,),
    ):
        captured["retry_attempts"] = retry_attempts
        return await send_request()

    monkeypatch.setattr(audit_routes, "_resolve_audit_service_url", _resolve)
    monkeypatch.setattr(audit_routes, "_get_proxy_client", _client)
    monkeypatch.setattr(audit_routes, "request_with_retry", _retry)

    response = await audit_routes._proxy_request(request, "toolbox/run")

    assert response.status_code == 200
    assert captured["retry_attempts"] == 0
    assert captured["method"] == "POST"
    assert captured["path"] == "/audit/toolbox/run"
