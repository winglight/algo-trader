from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.websockets import WebSocketState

from src.server.routes import websocket as websocket_routes
from src.server.routes.websocket import websocket_events
from src.server.websocket import WebSocketHub


class _FakeHub:
    def __init__(self) -> None:
        self.registered: list[str] = []
        self.unregistered: list[str] = []
        self.direct: list[tuple[str, dict[str, object]]] = []

    async def register_client(self, client_id, websocket, *, user=None):  # noqa: ANN001
        self.registered.append(client_id)

    async def unregister_client(self, client_id):  # noqa: ANN001
        self.unregistered.append(client_id)

    async def list_subscriptions(self, client_id):  # noqa: ANN001
        return []

    async def route_message(self, client_id, payload):  # noqa: ANN001
        topics = payload.get("topics") if isinstance(payload, dict) else None
        action = payload.get("action") if isinstance(payload, dict) else None
        return {
            "type": "ack",
            "action": action if isinstance(action, str) else "subscribe",
            "topics": topics if isinstance(topics, list) else [],
        }

    async def send_direct(self, client_id, payload):  # noqa: ANN001
        self.direct.append((client_id, payload))


class _FakeNotification:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def to_dict(self) -> dict[str, object]:
        return dict(self._payload)


class _FakeNotificationManager:
    async def list(
        self, *, limit: int = 100, unread_only: bool = False
    ):  # noqa: ARG002
        return [
            _FakeNotification(
                {
                    "id": "notification-1",
                    "title": "Market Data Recovery Escalated",
                    "message": "IB restart requested",
                    "severity": "warning",
                    "timestamp": "2026-06-08T00:00:00+00:00",
                    "channel": "system",
                }
            )
        ]

    async def stats(self) -> tuple[int, int]:
        return (1, 1)


class _FakeAccountClient:
    def __init__(self) -> None:
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []

    async def subscribe(self, *, client_id: str):  # noqa: ANN201
        self.subscribed.append(client_id)
        return {"status": "subscribed", "client_id": client_id}

    async def unsubscribe(self, *, client_id: str):  # noqa: ANN201
        self.unsubscribed.append(client_id)
        return {"status": "unsubscribed", "client_id": client_id}


class _FailingUnregisterHub(_FakeHub):
    async def unregister_client(self, client_id):  # noqa: ANN001
        self.unregistered.append(client_id)
        raise RuntimeError("unregister failed")


class _FakeReleaseManager:
    def __init__(self) -> None:
        self.released: list[str] = []

    async def release_client(self, client_id: str) -> None:
        self.released.append(client_id)


class _DisconnectedReceiveWebSocket:
    query_params = {"client_id": "client-1"}
    application_state = WebSocketState.CONNECTED

    def __init__(self, hub: _FakeHub) -> None:
        self.app = SimpleNamespace(
            state=SimpleNamespace(
                settings=object(),
                websocket_hub=hub,
                market_subscription_coordinator=None,
                market_stream_manager=None,
                auth_optional=True,
                anonymous_username="guest",
                anonymous_roles=(),
            )
        )
        self.accepted = False
        self.closed: tuple[int | None, str | None] | None = None
        self.sent: list[object] = []

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, *, code=None, reason=None) -> None:  # noqa: ANN001
        self.closed = (code, reason)

    async def receive_json(self):  # noqa: ANN201
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')

    async def send_json(self, payload) -> None:  # noqa: ANN001
        self.sent.append(payload)


@pytest.mark.asyncio
async def test_order_subscription_delivers_selected_query_without_browser_rest():
    from src.server.orders_stream import OrdersSnapshotBroadcaster

    hub = _FakeHub()
    query = {'scope': 'active', 'symbol': 'MNQ', 'page': 2, 'page_size': 40, 'query_id': 'query-2'}
    class Socket(_DisconnectedReceiveWebSocket):
        async def receive_json(self):
            if not getattr(self, 'received', False):
                self.received = True
                return {'action': 'subscribe', 'topics': ['orders.snapshot'], 'orders_query': query}
            raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')
    socket = Socket(hub)
    client = SimpleNamespace(list_orders=AsyncMock(return_value=SimpleNamespace(
        items=[], total=0, page=2, page_size=40, has_next=False)))
    socket.app.state.orders_snapshot_broadcaster = OrdersSnapshotBroadcaster(object(), hub, client)
    await websocket_events(socket)
    assert socket.accepted
    assert client.list_orders.call_args.args[0]['scope'] == 'active'
    assert client.list_orders.call_args.args[0]['page'] == 2
    assert client.list_orders.call_args.args[0]['page_size'] == 40
    event = hub.direct[0][1]
    assert event['event'] == 'orders.snapshot'
    assert event['payload']['metadata']['client_query'] == 'query-2'
    assert event['payload']['orders'] == []


@pytest.mark.asyncio
async def test_global_halt_subscription_checks_account_before_reading_and_pushes_scope(monkeypatch):
    from src.server.routes import risk

    account = "88d5ee41-e5ad-419e-9ff6-a8abbaca229a"
    unknown = "f9bb8e6f-d238-4c3c-8340-76bb58c7b13e"
    hub = _FakeHub()
    read = AsyncMock(return_value=SimpleNamespace(
        model_dump=lambda **_: {"daily_halt": True},
    ))

    class Socket(_DisconnectedReceiveWebSocket):
        async def receive_json(self):
            if not getattr(self, "received", False):
                self.received = True
                return {"action": "subscribe", "topics": [
                    f"risk.global_halt.{account}", f"risk.global_halt.{unknown}", "risk.global_halt.*",
                ]}
            return await super().receive_json()

    async def require_account(_request, account_id):
        if account_id != account:
            raise HTTPException(status_code=404)
        return account_id

    monkeypatch.setattr(risk, "_require_broker_account", require_account)
    monkeypatch.setattr(websocket_routes, "_authenticate_websocket", lambda *_a, **_k: {"username": "user"})
    socket = Socket(hub)
    socket.app.state.risk_client = SimpleNamespace(get_global_halt_diagnostics=read)
    await websocket_events(socket)
    read.assert_awaited_once_with(account)
    events = {frame["event"]: frame["payload"] for _, frame in hub.direct}
    assert events[f"risk.global_halt.{account}"] == {"daily_halt": True, "broker_account_id": account}
    assert events[f"risk.global_halt.{unknown}"] == {"unavailable": True}
    assert events["risk.global_halt.*"] == {"unavailable": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["USDCNH", ""])
async def test_market_subscription_rejection_keeps_routing_identity(symbol):
    from src.server.market_data import MarketDataServiceError

    topics = ["market_data.backfill.history", "market.price.latest-USDCNH"]
    hub = _FakeHub()
    hub.unsubscribe = AsyncMock()

    class Socket(_DisconnectedReceiveWebSocket):
        async def receive_json(self):
            if not getattr(self, "received", False):
                self.received = True
                return {"action": "subscribe", "topics": topics, "symbol": symbol, "timeframe": "1m"}
            raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')

    socket = Socket(hub)
    socket.app.state.market_subscription_coordinator = SimpleNamespace(
        topics_require_symbol=lambda _: True,
        subscribe=AsyncMock(side_effect=MarketDataServiceError("IB did not return a conId")),
        release_client=AsyncMock(),
    )
    await websocket_events(socket)
    rejection = next(frame for frame in socket.sent if frame.get("type") == "error")
    assert rejection["action"] == "subscribe"
    assert rejection["topics"] == topics
    assert rejection["symbol"] == symbol
    assert rejection["timeframe"] == "1m"
    hub.unsubscribe.assert_awaited_once_with("client-1", topics)
    if symbol:
        assert rejection["message"] == "IB did not return a conId"
    else:
        assert rejection["message"] == "Symbol is required for market data subscriptions"


class _SubscribeNotificationsWebSocket(_DisconnectedReceiveWebSocket):
    def __init__(self, hub: _FakeHub) -> None:
        super().__init__(hub)
        self.app.state.notifications = _FakeNotificationManager()
        self._received = False

    async def receive_json(self):  # noqa: ANN201
        if not self._received:
            self._received = True
            return {"action": "subscribe", "topics": ["notifications"]}
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


class _SubscribeCurrentUserWebSocket(_DisconnectedReceiveWebSocket):
    def __init__(self, hub: _FakeHub) -> None:
        super().__init__(hub)
        self._received = False

    async def receive_json(self):  # noqa: ANN201
        if not self._received:
            self._received = True
            return {"action": "subscribe", "topics": ["auth.current"]}
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


class _SubscribeStrategySpecRuntimeWebSocket(_DisconnectedReceiveWebSocket):
    def __init__(self, hub: _FakeHub) -> None:
        super().__init__(hub)
        self.app.state.strategy_spec_runtime_snapshot_provider = (
            lambda: [
                {
                    "deploymentId": 8,
                    "reason": "subscription_snapshot",
                    "deployment": {"deploymentId": 8, "status": "running"},
                    "runtimeLogGroups": {
                        "risk": [{"eventName": "workflow.risk_node_evaluated"}],
                        "signal": [{"eventName": "signal.not_generated"}],
                    },
                }
            ]
        )
        self._received = False

    async def receive_json(self):  # noqa: ANN201
        if not self._received:
            self._received = True
            return {"action": "subscribe", "topics": ["strategy_spec.runtime"]}
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


class _SubscribeOneStrategySpecRuntimeWebSocket(_SubscribeStrategySpecRuntimeWebSocket):
    async def receive_json(self):  # noqa: ANN201
        if not self._received:
            self._received = True
            return {
                "action": "subscribe",
                "topics": ["strategy_spec.runtime.deployment.8"],
            }
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


class _SubscribeLicenseRecoveryWebSocket(_DisconnectedReceiveWebSocket):
    def __init__(self, hub: _FakeHub) -> None:
        super().__init__(hub)
        self.app.state.license_recovery_events = {
            "recovery_guest": {
                "username": "guest",
                "event": {
                    "operation_id": "recovery_guest",
                    "type": "progress",
                    "phase": "ready",
                    "service": "broker-runner",
                    "progress": 55,
                },
            },
            "recovery_other": {
                "username": "other-user",
                "event": {
                    "operation_id": "recovery_other",
                    "type": "complete",
                    "phase": "complete",
                    "progress": 100,
                },
            },
        }
        self._received = False

    async def receive_json(self):  # noqa: ANN201
        if not self._received:
            self._received = True
            return {"action": "subscribe", "topics": ["license.recovery"]}
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


class _SubscribeAccountWebSocket(_DisconnectedReceiveWebSocket):
    def __init__(self, hub: _FakeHub, account_client: _FakeAccountClient) -> None:
        super().__init__(hub)
        self.app.state.account_client = account_client
        self._received = False

    async def receive_json(self):  # noqa: ANN201
        if not self._received:
            self._received = True
            return {
                "action": "subscribe",
                "topics": ["account.snapshot", "positions.update"],
            }
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


class _SubscribeThenUnsubscribeAccountWebSocket(_DisconnectedReceiveWebSocket):
    def __init__(self, hub: _FakeHub, account_client: _FakeAccountClient) -> None:
        super().__init__(hub)
        self.app.state.account_client = account_client
        self._received_count = 0

    async def receive_json(self):  # noqa: ANN201
        self._received_count += 1
        if self._received_count == 1:
            return {
                "action": "subscribe",
                "topics": ["account.snapshot", "positions.update"],
            }
        if self._received_count == 2:
            return {
                "action": "unsubscribe",
                "topics": ["account.snapshot", "positions.update"],
            }
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


@pytest.mark.asyncio
async def test_websocket_receive_disconnected_runtime_error_is_cleanup_only() -> None:
    hub = _FakeHub()
    websocket = _DisconnectedReceiveWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.accepted is True
    assert hub.registered == ["client-1"]
    assert hub.unregistered == ["client-1"]
    assert websocket.sent[0]["type"] == "welcome"


@pytest.mark.asyncio
async def test_websocket_disconnect_releases_market_resources_when_hub_cleanup_fails() -> None:
    hub = _FailingUnregisterHub()
    stream_manager = _FakeReleaseManager()
    coordinator = _FakeReleaseManager()
    websocket = _DisconnectedReceiveWebSocket(hub)
    websocket.app.state.market_stream_manager = stream_manager
    websocket.app.state.market_subscription_coordinator = coordinator

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert hub.unregistered == ["client-1"]
    assert stream_manager.released == ["client-1"]
    assert coordinator.released == ["client-1"]


@pytest.mark.asyncio
async def test_websocket_rejects_invalid_token_before_accept() -> None:
    hub = _FakeHub()
    websocket = _DisconnectedReceiveWebSocket(hub)
    websocket.query_params = {"client_id": "client-1", "token": "invalid"}
    websocket.app.state.auth_optional = False

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.accepted is True
    assert websocket.closed == (1008, "token invalid")
    assert hub.registered == []


@pytest.mark.asyncio
async def test_websocket_accepts_public_access_token_when_anonymous_enabled() -> None:
    hub = _FakeHub()
    websocket = _DisconnectedReceiveWebSocket(hub)
    websocket.query_params = {
        "client_id": "client-1",
        "token": "public-access-token",
    }

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.accepted is True
    assert websocket.closed is None
    assert hub.registered == ["client-1"]
    assert hub.unregistered == ["client-1"]
    assert websocket.sent[0]["type"] == "welcome"


@pytest.mark.asyncio
async def test_websocket_hub_broadcasts_private_auth_updates_to_same_user_only() -> None:
    hub = WebSocketHub(allowed_topics={"auth.current"})
    alice = _DisconnectedReceiveWebSocket(_FakeHub())
    bob = _DisconnectedReceiveWebSocket(_FakeHub())
    await hub.register_client("alice-1", alice, user={"username": "alice"})  # type: ignore[arg-type]
    await hub.register_client("bob-1", bob, user={"username": "bob"})  # type: ignore[arg-type]
    await hub.subscribe("alice-1", ["auth.current"])
    await hub.subscribe("bob-1", ["auth.current"])

    await hub.broadcast_to_user(
        "auth.current",
        {"username": "alice", "language": "zh"},
        username="alice",
    )

    assert len(alice.sent) == 1
    assert alice.sent[0]["event"] == "auth.current"
    assert alice.sent[0]["payload"]["language"] == "zh"
    assert bob.sent == []


@pytest.mark.asyncio
async def test_websocket_notifications_subscribe_pushes_initial_snapshot() -> None:
    hub = _FakeHub()
    websocket = _SubscribeNotificationsWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.sent[1] == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["notifications"],
    }
    assert hub.direct[0][0] == "client-1"
    event = hub.direct[0][1]
    assert event["type"] == "event"
    assert event["event"] == "notifications"
    payload = event["payload"]
    assert isinstance(payload, dict)
    assert payload["snapshot"] is True
    assert payload["total"] == 1
    assert payload["unread"] == 1
    assert payload["items"][0]["id"] == "notification-1"


@pytest.mark.asyncio
async def test_websocket_auth_current_subscribe_pushes_current_user_snapshot(
    monkeypatch,
) -> None:
    hub = _FakeHub()
    websocket = _SubscribeCurrentUserWebSocket(hub)
    monkeypatch.setattr(
        websocket_routes,
        "build_current_user_payload",
        lambda **values: {
            "username": values["username"],
            "roles": list(values["roles"]),
            "expires_at": values["expires_at"],
            "language": "zh",
        },
    )

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.sent[1] == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["auth.current"],
    }
    assert hub.direct[0][0] == "client-1"
    event = hub.direct[0][1]
    assert event["event"] == "auth.current"
    assert event["payload"]["username"] == "guest"
    assert event["payload"]["language"] == "zh"


@pytest.mark.asyncio
async def test_websocket_strategy_spec_runtime_subscribe_pushes_initial_snapshot() -> None:
    hub = _FakeHub()
    websocket = _SubscribeStrategySpecRuntimeWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.sent[1] == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["strategy_spec.runtime"],
    }
    assert hub.direct[0][0] == "client-1"
    event = hub.direct[0][1]
    assert event["type"] == "event"
    assert event["event"] == "strategy_spec.runtime"
    payload = event["payload"]
    assert isinstance(payload, dict)
    assert payload["deploymentId"] == 8
    assert payload["reason"] == "subscription_snapshot"
    assert payload["runtimeLogGroups"]["risk"][0]["eventName"] == "workflow.risk_node_evaluated"
    assert payload["runtimeLogGroups"]["signal"][0]["eventName"] == "signal.not_generated"


@pytest.mark.asyncio
async def test_websocket_strategy_spec_runtime_supports_deployment_scoped_snapshot() -> None:
    hub = _FakeHub()
    websocket = _SubscribeOneStrategySpecRuntimeWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.sent[1] == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["strategy_spec.runtime.deployment.8"],
    }
    assert len(hub.direct) == 1
    event = hub.direct[0][1]
    assert event["event"] == "strategy_spec.runtime.deployment.8"
    assert event["payload"]["deploymentId"] == 8


@pytest.mark.asyncio
async def test_websocket_license_recovery_subscribe_replays_only_current_user_state() -> None:
    hub = _FakeHub()
    websocket = _SubscribeLicenseRecoveryWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.sent[1] == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["license.recovery"],
    }
    assert len(hub.direct) == 1
    event = hub.direct[0][1]
    assert event["event"] == "license.recovery"
    assert event["payload"]["operation_id"] == "recovery_guest"


@pytest.mark.asyncio
async def test_websocket_account_subscribe_starts_downstream_updates() -> None:
    hub = _FakeHub()
    account_client = _FakeAccountClient()
    websocket = _SubscribeAccountWebSocket(hub, account_client)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.sent[1] == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["account.snapshot", "positions.update"],
    }
    assert account_client.subscribed == ["client-1"]
    assert account_client.unsubscribed == ["client-1"]


@pytest.mark.asyncio
async def test_websocket_account_unsubscribe_stops_downstream_updates_once() -> None:
    hub = _FakeHub()
    account_client = _FakeAccountClient()
    websocket = _SubscribeThenUnsubscribeAccountWebSocket(hub, account_client)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert account_client.subscribed == ["client-1"]
    assert account_client.unsubscribed == ["client-1"]
