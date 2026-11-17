"""Real proxy failure boundaries with isolated discovery and HTTP peers."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from ati_shared_sdk.common.discovery import ServiceDiscoveryError
from tests.test_copilot_proxy_disconnect import fixture_app, request_messages
from src.server.routes import copilot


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
