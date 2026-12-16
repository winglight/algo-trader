"""Real proxy failure boundaries with isolated discovery and HTTP peers."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from ati_shared_sdk.common.discovery import ServiceDiscoveryError
from ati_shared_sdk.common.http_security import get_current_user
from src.server.routes import copilot
from tests.test_copilot_proxy_disconnect import fixture_app, request_messages, scope_for


@pytest.mark.parametrize("path", ["/capabilities", "/sessions/fixture/events"])
def test_failed_discovery_returns_typed_unavailable_without_sending(monkeypatch, path):
    app = fixture_app(monkeypatch)
    resolver = AsyncMock(side_effect=ServiceDiscoveryError("private discovery detail"))
    app.state.copilot_service_resolver = SimpleNamespace(resolve=resolver)
    client = Mock(side_effect=AssertionError("Unavailable discovery must not send"))
    monkeypatch.setattr(copilot.httpx, "AsyncClient", client)
    sent = asyncio.run(request_messages(app, "GET", "/copilot" + path, [
        {"type": "http.request", "body": b"", "more_body": False}]))
    assert sent[0]["status"] == 503
    body = b"".join(item.get("body", b"") for item in sent[1:])
    assert b"COPILOT_UNAVAILABLE" in body and b"private" not in body
    resolver.assert_awaited_once()
    client.assert_not_called()


@pytest.mark.parametrize("status", [200, 500])
def test_response_body_transport_failure_is_503_and_closes_every_resource(monkeypatch, status):
    app = fixture_app(monkeypatch)
    closed = []

    class BrokenBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"partial":'
            raise httpx.ReadError("private response detail")

        async def aclose(self):
            closed.append("body")

    requests = []
    def native(request):
        requests.append(request)
        return httpx.Response(status, stream=BrokenBody())

    app.state.copilot_transport = httpx.MockTransport(native)
    original_client = copilot.httpx.AsyncClient
    class RecordingClient(original_client):
        async def aclose(self):
            closed.append("client")
            await super().aclose()
    monkeypatch.setattr(copilot.httpx, "AsyncClient", RecordingClient)
    sent = asyncio.run(request_messages(app, "POST", "/copilot/sessions/resolve", [
        {"type": "http.request", "body": b'{"scope":{}}', "more_body": False}]))
    assert sent[0]["status"] == 503
    body = b"".join(item.get("body", b"") for item in sent[1:])
    assert b"COPILOT_UNAVAILABLE" in body and b"partial" not in body and b"private" not in body
    assert len(requests) == 1 and closed == ["body", "client"]


def test_programming_error_in_discovery_is_not_hidden_as_transport_failure(monkeypatch):
    app = fixture_app(monkeypatch)
    app.state.copilot_service_resolver = SimpleNamespace(resolve=AsyncMock(side_effect=ValueError("bad fixture")))
    with pytest.raises(ValueError, match="bad fixture"):
        asyncio.run(request_messages(app, "GET", "/copilot/capabilities", [
            {"type": "http.request", "body": b"", "more_body": False}]))


def test_interrupted_copilot_stream_ends_cleanly_and_preserves_the_reconnect_cursor(monkeypatch):
    app = fixture_app(monkeypatch)
    user = scope_for(app, 'GET', '/')['state']['user']
    app.dependency_overrides[get_current_user] = lambda: user

    @app.middleware('http')
    async def authenticate(request, call_next):
        request.state.user = user
        return await call_next(request)

    opened, closed = [], []

    class Events(httpx.AsyncByteStream):
        def __init__(self, cursor):
            self.cursor = cursor

        async def __aiter__(self):
            yield f'id: {self.cursor + 1}\ndata: {{}}\n\n'.encode()
            if self.cursor == 7:
                raise httpx.RemoteProtocolError('incomplete chunked read')

        async def aclose(self):
            closed.append(self.cursor)

    def native(request):
        cursor = int(request.headers['last-event-id'])
        opened.append(cursor)
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, stream=Events(cursor))

    app.state.copilot_transport = httpx.MockTransport(native)
    path = '/copilot/sessions/fixture/events'
    with TestClient(app) as client:
        assert client.get(path, headers={'Last-Event-ID': '7'}).text == 'id: 8\ndata: {}\n\n'
        assert client.get(path, headers={'Last-Event-ID': '8'}).text == 'id: 9\ndata: {}\n\n'
    assert opened == closed == [7, 8]


@pytest.mark.parametrize("initial", ["connect", "http_503"])
def test_event_stream_refreshes_stale_endpoint_once_with_original_cursor(monkeypatch, initial):
    app = fixture_app(monkeypatch)
    resolver = AsyncMock(side_effect=[
        SimpleNamespace(base_url="http://stale-copilot.invalid"),
        SimpleNamespace(base_url="http://current-copilot.invalid"),
    ])
    app.state.copilot_service_resolver = SimpleNamespace(resolve=resolver)
    user = scope_for(app, "GET", "/")["state"]["user"]
    app.dependency_overrides[get_current_user] = lambda: user

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.user = user
        return await call_next(request)

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"id: 8\ndata: {}\n\n"

    opened = []

    def native(request):
        opened.append(request.url.host)
        assert request.headers["last-event-id"] == "7"
        if request.url.host == "stale-copilot.invalid":
            if initial == "connect":
                raise httpx.ConnectError("offline stale peer")
            return httpx.Response(503)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Events())

    app.state.copilot_transport = httpx.MockTransport(native)
    with TestClient(app) as client:
        response = client.get("/copilot/sessions/fixture/events", headers={"Last-Event-ID": "7"})
    assert response.text == "id: 8\ndata: {}\n\n"
    assert opened == ["stale-copilot.invalid", "current-copilot.invalid"]
    assert [call.kwargs for call in resolver.await_args_list] == [{}, {"force": True}]


@pytest.mark.parametrize("recovers", [True, False])
def test_event_stream_retries_two_connect_failures_within_one_budget(monkeypatch, recovers):
    app = fixture_app(monkeypatch)
    resolver = AsyncMock(return_value=SimpleNamespace(base_url="http://copilot.invalid"))
    app.state.copilot_service_resolver = SimpleNamespace(resolve=resolver)
    delay = AsyncMock()
    monkeypatch.setattr(copilot, "sleep", delay)
    user = scope_for(app, "GET", "/")["state"]["user"]
    app.dependency_overrides[get_current_user] = lambda: user

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.user = user
        request.state.request_id = "fixture-trace"
        return await call_next(request)

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"id: 8\ndata: {}\n\n"

    opened = []

    def native(request):
        opened.append(request)
        assert request.headers["last-event-id"] == "7"
        assert request.headers["x-request-id"] == "fixture-trace"
        if len(opened) < 3 or not recovers:
            raise httpx.ConnectError("fixture service starting")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Events())

    app.state.copilot_transport = httpx.MockTransport(native)
    with TestClient(app) as client:
        response = client.get("/copilot/sessions/fixture/events", headers={"Last-Event-ID": "7"})
    assert len(opened) == 3
    assert [call.kwargs for call in resolver.await_args_list] == [{}, {"force": True}, {"force": True}]
    delay.assert_awaited_once_with(copilot._STREAM_STARTUP_RETRY_DELAY_SECONDS)
    if recovers:
        assert response.status_code == 200 and response.text == "id: 8\ndata: {}\n\n"
    else:
        assert response.status_code == 503
        assert response.json() == {"detail": {"code": "COPILOT_UNAVAILABLE"}}


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
def test_interrupted_outbound_send_closes_client_without_replaying(monkeypatch, failure):
    app = fixture_app(monkeypatch)
    original_client = copilot.httpx.AsyncClient
    clients, requests = [], []

    class RecordingClient(original_client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            clients.append(self)

    monkeypatch.setattr(copilot.httpx, "AsyncClient", RecordingClient)

    async def check():
        sending = asyncio.Event()

        async def native(request):
            requests.append(request)
            sending.set()
            if failure is RuntimeError:
                raise RuntimeError("offline interrupted sender")
            await asyncio.Event().wait()

        app.state.copilot_transport = httpx.MockTransport(native)
        task = asyncio.create_task(request_messages(app, "POST", "/copilot/sessions/resolve", [
            {"type": "http.request", "body": b'{"scope":{}}', "more_body": False}]))
        try:
            await asyncio.wait_for(sending.wait(), 1)
            if failure is asyncio.CancelledError:
                task.cancel()
            with pytest.raises(failure):
                await task
            assert len(requests) == len(clients) == 1
            assert clients[0].is_closed, "Every interrupted proxy owns and closes its upstream client"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            # Close the pre-fix leaked fixture too; no test resource may escape.
            for client in clients:
                await client.aclose()

    asyncio.run(check())
