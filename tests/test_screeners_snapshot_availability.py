from types import SimpleNamespace
from unittest.mock import AsyncMock
import logging
import pytest
from ati_shared_sdk.common.screeners_api import ScreenersServiceUnavailable
from src.server.routes import websocket as routes

@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "Screeners service endpoint is not registered",
    "Screeners service request failed",
    "Screeners service returned invalid JSON",
])
async def test_unavailable_is_explicit_and_diagnostic(monkeypatch, caplog, reason):
    monkeypatch.setattr(routes, "screeners_access_allowed", lambda app: True)
    client = SimpleNamespace(runtime_snapshots=AsyncMock(side_effect=ScreenersServiceUnavailable(reason)))
    monkeypatch.setattr(routes, "screeners_client_for_app", lambda app: client)
    hub = SimpleNamespace(send_direct=AsyncMock())
    with caplog.at_level(logging.WARNING):
        await routes._push_screeners_runtime_snapshot(object(), hub, "client")
    hub.send_direct.assert_awaited_once_with("client", {
        "type": "error", "action": "subscribe",
        "topic": "screener.runtime.summary", "code": "screeners_service_unavailable",
    })
    assert "Screeners runtime snapshot unavailable: reason=" in caplog.text
    assert caplog.records[-1].levelno == logging.WARNING
    assert caplog.records[-1].exc_info is None

@pytest.mark.asyncio
async def test_disabled_feature_never_discovers_or_sends_snapshot(monkeypatch):
    monkeypatch.setattr(routes, "screeners_access_allowed", lambda app: False)
    def unexpected(app):
        raise AssertionError("disabled feature must not request service")
    monkeypatch.setattr(routes, "screeners_client_for_app", unexpected)
    hub = SimpleNamespace(send_direct=AsyncMock())
    await routes._push_screeners_runtime_snapshot(object(), hub, "client")
    hub.send_direct.assert_not_called()

@pytest.mark.asyncio
async def test_unexpected_bug_is_not_relabelled_as_service_unavailability(monkeypatch, caplog):
    monkeypatch.setattr(routes, "screeners_access_allowed", lambda app: True)
    client = SimpleNamespace(runtime_snapshots=AsyncMock(side_effect=ValueError("programming bug")))
    monkeypatch.setattr(routes, "screeners_client_for_app", lambda app: client)
    hub = SimpleNamespace(send_direct=AsyncMock())
    with caplog.at_level(logging.ERROR):
        await routes._push_screeners_runtime_snapshot(object(), hub, "client")
    assert "programming bug" in caplog.text
    hub.send_direct.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize("cause", [ValueError("input_value={token:secret}"), __import__("httpx").ConnectError("https://user:secret@host/path?token=secret")])
async def test_transport_cause_secrets_are_not_logged(monkeypatch, caplog, cause):
    import httpx
    monkeypatch.setattr(routes, "screeners_access_allowed", lambda app: True)
    error = ScreenersServiceUnavailable("Screeners service request failed")
    error.__cause__ = cause
    client = SimpleNamespace(runtime_snapshots=AsyncMock(side_effect=error))
    monkeypatch.setattr(routes, "screeners_client_for_app", lambda app: client)
    with caplog.at_level(logging.WARNING):
        await routes._push_screeners_runtime_snapshot(object(), SimpleNamespace(send_direct=AsyncMock()), "client")
    assert "reason=request_failed" in caplog.text
    assert f"cause_type={type(cause).__name__}" in caplog.text
    assert "secret" not in caplog.text
    assert "https://" not in caplog.text
