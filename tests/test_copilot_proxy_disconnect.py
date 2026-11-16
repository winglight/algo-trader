"""Offline ASGI regressions for interrupted Copilot request bodies."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from ati_shared_sdk.common.http_security import AuthenticatedUser
from src.server.routes import copilot


def fixture_app(monkeypatch):
    monkeypatch.setenv("ATI_COPILOT_ENABLED", "true")
    app = FastAPI()
    app.state.settings = SimpleNamespace(jwt_secret="offline-fixture-secret")

    class Resolver:
        async def resolve(self):
            return SimpleNamespace(base_url="http://offline-copilot.invalid")

    app.state.copilot_service_resolver = Resolver()
    app.include_router(copilot.router)
    return app


def scope_for(app, method, path):
    now = datetime.now(timezone.utc)
    user = AuthenticatedUser("offline-user", ("user",), now, now + timedelta(minutes=5))
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "headers": [], "app": app,
        "state": {"user": user}, "server": ("offline", 80), "client": ("offline", 1),
    }


async def request_messages(app, method, path, incoming):
    iterator = iter(incoming)
    sent = []

    async def receive():
        return next(iterator, {"type": "http.disconnect"})

    async def send(message):
        sent.append(message)

    await app(scope_for(app, method, path), receive, send)
    return sent


@pytest.mark.parametrize("prefix", ["/copilot", "/api/copilot"])
@pytest.mark.parametrize("method,path", [("GET", "/capabilities"), ("POST", "/sessions/resolve")])
@pytest.mark.parametrize("partial", [False, True])
def test_disconnected_request_is_499_without_opening_upstream(monkeypatch, prefix, method, path, partial):
    app = fixture_app(monkeypatch)
    client = Mock(side_effect=AssertionError("Disconnected request must not open an upstream client"))
    monkeypatch.setattr(copilot.httpx, "AsyncClient", client)
    incoming = ([{"type": "http.request", "body": b'{"scope":', "more_body": True}] if partial else [])
    incoming.append({"type": "http.disconnect"})

    sent = asyncio.run(request_messages(app, method, prefix + path, incoming))

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 499
    assert (b"cache-control", b"no-store") in sent[0]["headers"]
    assert b"".join(item.get("body", b"") for item in sent[1:]) == b""
    client.assert_not_called()


def test_complete_body_is_forwarded_once_even_if_disconnect_is_next(monkeypatch):
    app = fixture_app(monkeypatch)
    chunks = [b'{"scope":', b'{"domain":"chart"}}']
    seen = []

    def native(request):
        seen.append(request)
        assert request.method == "POST"
        assert request.url.path == "/copilot/sessions/resolve"
        assert request.content == b"".join(chunks)
        return httpx.Response(200, json={"id": "offline-session"})

    app.state.copilot_transport = httpx.MockTransport(native)
    sent = asyncio.run(request_messages(app, "POST", "/copilot/sessions/resolve", [
        {"type": "http.request", "body": chunks[0], "more_body": True},
        {"type": "http.request", "body": chunks[1], "more_body": False},
        {"type": "http.disconnect"},
    ]))
    assert sent[0]["status"] == 200
    assert len(seen) == 1


@pytest.mark.parametrize("size,status", [(512 * 1024, 200), (512 * 1024 + 1, 413)])
def test_body_size_limit_is_preserved(monkeypatch, size, status):
    app = fixture_app(monkeypatch)
    seen = []

    def native(request):
        seen.append(request)
        assert len(request.content) == size
        return httpx.Response(200, json={})

    app.state.copilot_transport = httpx.MockTransport(native)
    sent = asyncio.run(request_messages(app, "POST", "/copilot/sessions/resolve", [
        {"type": "http.request", "body": b"x" * size, "more_body": False},
    ]))
    assert sent[0]["status"] == status
    assert len(seen) == (1 if status == 200 else 0)


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
def test_other_receive_failures_are_not_hidden(monkeypatch, error_type):
    app = fixture_app(monkeypatch)
    client = Mock(side_effect=AssertionError("Failed request must not open an upstream client"))
    monkeypatch.setattr(copilot.httpx, "AsyncClient", client)

    async def check():
        async def receive():
            raise error_type("offline receive failure")

        scope = scope_for(app, "POST", "/copilot/sessions/resolve")
        request = Request(scope, receive)
        with pytest.raises(error_type):
            await copilot.proxy("sessions/resolve", request, scope["state"]["user"])

    asyncio.run(check())
    client.assert_not_called()
