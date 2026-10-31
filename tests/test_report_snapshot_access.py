"""Report DTO fan-out has the same local license/capability boundary as GET.

All license reads below are synthetic; no heartbeat or external service is used.
"""
from types import SimpleNamespace

import pytest
from starlette.websockets import WebSocketState

from src.server import license as license_checks
from src.server import websocket as websocket_module
from src.server.websocket import WebSocketHub


class License:
    def __init__(self):
        self.service_allowed = True
        self.reports_allowed = True
        self.fail_snapshot = False
        self.reads = 0

    def is_service_allowed(self, service):
        assert service == "strategy_spec"
        return self.service_allowed

    def snapshot(self):
        self.reads += 1
        if self.fail_snapshot:
            raise OSError("synthetic unavailable store")
        return {"runtime_lease": {"entitlements": {
            "local_trading.reports.enabled": self.reports_allowed}}}

    def heartbeat_runtime_lease(self):
        raise AssertionError("Offline tests must never renew/heartbeat a license")


class Socket:
    client_state = WebSocketState.CONNECTED
    application_state = WebSocketState.CONNECTED

    def __init__(self):
        self.messages = []
        self.closed = False
        # Simulate a stale HTTP/request snapshot retained by a long-lived socket.
        self.scope = {"type": "websocket", "app": SimpleNamespace(state=SimpleNamespace()),
                      "state": {"request_license_snapshot": {"runtime_lease": {
                          "entitlements": {"local_trading.reports.enabled": True}}}}}

    async def send_json(self, message):
        self.messages.append(message)

    async def close(self, code):
        self.closed = True


@pytest.fixture
def access(monkeypatch):
    manager = License()
    monkeypatch.setattr(license_checks, "get_license_manager", lambda request: manager)

    async def valid_browser(socket, **kwargs):
        return True

    monkeypatch.setattr(websocket_module, "guard_browser_websocket", valid_browser)
    return manager


SNAPSHOT = {"reportId": "combo-test", "reportType": "combination",
            "combination": {"comboId": "combo-test", "revision": 1, "netRealizedPnl": "12"}}


@pytest.mark.asyncio
async def test_allowed_report_snapshot_passes_actual_hub_and_existing_checks(access):
    hub, socket = WebSocketHub(), Socket()
    await hub.register_client("c", socket)
    await hub.subscribe("c", ["strategy_spec.reports"])
    await hub.broadcast("strategy_spec.reports", SNAPSHOT)
    assert socket.messages[0]["payload"] == SNAPSHOT
    assert access.reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("deny", ["service", "capability", "unavailable"])
async def test_unlicensed_or_unreadable_snapshot_is_not_sent(access, deny):
    access.service_allowed = deny != "service"
    access.reports_allowed = deny != "capability"
    access.fail_snapshot = deny == "unavailable"
    hub, socket = WebSocketHub(), Socket()
    await hub.register_client("c", socket)
    await hub.subscribe("c", ["strategy_spec.reports"])
    await hub.broadcast("strategy_spec.reports", SNAPSHOT)
    assert socket.messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", ["service", "capability"])
async def test_revocation_checked_on_each_send_despite_socket_cached_grant(access, revoke):
    hub, socket = WebSocketHub(), Socket()
    await hub.register_client("c", socket)
    message = {"type": "event", "event": "strategy_spec.reports", "payload": SNAPSHOT}
    await hub.send_direct("c", message)
    assert len(socket.messages) == 1
    if revoke == "service":
        access.service_allowed = False
    else:
        access.reports_allowed = False
    await hub.send_direct("c", message)
    assert len(socket.messages) == 1
    assert access.reads == 2
    # The long-lived connection's cached state was neither read nor overwritten.
    assert socket.scope["state"]["request_license_snapshot"]["runtime_lease"]["entitlements"]["local_trading.reports.enabled"]


@pytest.mark.asyncio
async def test_existing_id_only_invalidation_does_not_gain_new_gate(access):
    access.service_allowed = access.reports_allowed = False
    hub, socket = WebSocketHub(), Socket()
    await hub.register_client("c", socket)
    await hub.subscribe("c", ["strategy_spec.reports"])
    await hub.broadcast("strategy_spec.reports", {"reportId": "combo-test", "reportType": "combination"})
    assert len(socket.messages) == 1
    assert access.reads == 0


@pytest.mark.asyncio
async def test_existing_browser_authentication_guard_still_precedes_snapshot_gate(access, monkeypatch):
    async def revoked_browser(socket, **kwargs):
        return False
    monkeypatch.setattr(websocket_module, "guard_browser_websocket", revoked_browser)
    hub, socket = WebSocketHub(), Socket()
    await hub.register_client("c", socket)
    await hub.send_direct("c", {"event": "strategy_spec.reports", "payload": SNAPSHOT})
    assert socket.messages == []
    assert socket.closed
    assert access.reads == 0
