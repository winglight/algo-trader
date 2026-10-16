from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

import pytest

from ati_shared_sdk.common.broker.errors import BrokerContractError, BrokerOrderError
from src.broker_adapters.projectx_topstep.client import (
    ProjectXAuthenticationError,
    ProjectXGatewayClient,
    ProjectXSignalRConnection,
    RECORD_SEPARATOR,
)


class FakeTransport:
    def __init__(self, responses: Mapping[str, list[Any]]) -> None:
        self.responses = {key: list(value) for key, value in responses.items()}
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    async def post(
        self,
        path: str,
        *,
        json_body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> Mapping[str, Any]:
        self.calls.append({"path": path, "body": dict(json_body), "headers": dict(headers)})
        response = self.responses[path].pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self) -> None:
        self.closed = True


def success(**payload: Any) -> dict[str, Any]:
    return {"success": True, "errorCode": 0, "errorMessage": None, **payload}


def client_settings(**overrides: Any) -> dict[str, Any]:
    return {
        "username": "user-1",
        "api_key": "secret-key",
        "api_base_url": "https://api.topstepx.test",
        "account": "TOPSTEP-123",
        "live": False,
        **overrides,
    }


def base_responses() -> dict[str, list[Any]]:
    return {
        "/api/Auth/loginKey": [success(token="jwt-token")],
        "/api/Account/search": [
            success(
                accounts=[
                    {
                        "id": 123,
                        "name": "TOPSTEP-123",
                        "balance": 50000,
                        "canTrade": True,
                        "isVisible": True,
                        "simulated": True,
                    }
                ]
            )
        ],
        "/api/Contract/available": [
            success(
                contracts=[
                    {
                        "id": "CON.F.US.MNQ.U26",
                        "name": "MNQU6",
                        "description": "Micro E-mini Nasdaq-100",
                        "tickSize": 0.25,
                        "tickValue": 0.5,
                        "activeContract": True,
                        "symbolId": "F.US.MNQ",
                    }
                ]
            )
        ],
    }


@pytest.mark.asyncio
async def test_gateway_mutation_rejection_is_known_and_never_classified_as_disconnect() -> None:
    responses = base_responses()
    responses["/api/Order/place"] = [
        {"success": False, "errorCode": 7, "errorMessage": "account disabled"}
    ]
    transport = FakeTransport(responses)
    client = ProjectXGatewayClient(client_settings(), transport=transport)

    with pytest.raises(BrokerOrderError) as exc_info:
        await client.place_order(
            {
                "accountId": 123,
                "contractId": "CON.F.US.MNQ.U26",
                "type": 2,
                "side": 0,
                "size": 1,
                "customTag": "known-rejection",
            }
        )

    assert exc_info.value.code == "provider_operation_rejected"
    assert exc_info.value.details["errorCode"] == 7
    assert len([call for call in transport.calls if call["path"] == "/api/Order/place"]) == 1


@pytest.mark.asyncio
async def test_gateway_auth_account_and_active_mnq_resolution_are_strict() -> None:
    transport = FakeTransport(base_responses())
    client = ProjectXGatewayClient(client_settings(), transport=transport)

    await client.authenticate()
    account = await client.select_account()
    contract = await client.resolve_mnq_contract()

    assert account["id"] == 123
    assert contract["id"] == "CON.F.US.MNQ.U26"
    assert transport.calls[0] == {
        "path": "/api/Auth/loginKey",
        "body": {"userName": "user-1", "apiKey": "secret-key"},
        "headers": {},
    }
    assert transport.calls[1]["headers"] == {"Authorization": "Bearer jwt-token"}
    assert client.call_counts == {"auth": 1, "account": 1, "contract": 1}


@pytest.mark.asyncio
async def test_gateway_renews_once_after_authenticated_read_is_rejected() -> None:
    responses = base_responses()
    responses["/api/Auth/loginKey"] = [success(token="old"), success(token="new")]
    responses["/api/Account/search"] = [
        ProjectXAuthenticationError("expired"),
        success(accounts=[{"id": 123, "name": "TOPSTEP-123", "isVisible": True}]),
    ]
    transport = FakeTransport(responses)
    client = ProjectXGatewayClient(client_settings(), transport=transport)

    account = await client.select_account()

    assert account["id"] == 123
    assert [call["path"] for call in transport.calls] == [
        "/api/Auth/loginKey",
        "/api/Account/search",
        "/api/Auth/loginKey",
        "/api/Account/search",
    ]
    assert transport.calls[-1]["headers"]["Authorization"] == "Bearer new"


@pytest.mark.asyncio
async def test_gateway_rejects_ambiguous_active_mnq_without_explicit_contract_id() -> None:
    responses = base_responses()
    contract = responses["/api/Contract/available"][0]["contracts"][0]
    responses["/api/Contract/available"][0]["contracts"].append(
        {**contract, "id": "CON.F.US.MNQ.Z26", "name": "MNQZ6"}
    )
    client = ProjectXGatewayClient(client_settings(), transport=FakeTransport(responses))

    with pytest.raises(BrokerContractError, match="2 matches"):
        await client.resolve_mnq_contract()


@pytest.mark.asyncio
async def test_gateway_explicit_contract_id_resolves_rollover_ambiguity() -> None:
    responses = base_responses()
    contract = responses["/api/Contract/available"][0]["contracts"][0]
    responses["/api/Contract/available"][0]["contracts"].append(
        {**contract, "id": "CON.F.US.MNQ.Z26", "name": "MNQZ6"}
    )
    client = ProjectXGatewayClient(
        client_settings(active_contract_id="CON.F.US.MNQ.Z26"),
        transport=FakeTransport(responses),
    )

    resolved = await client.resolve_mnq_contract()

    assert resolved["id"] == "CON.F.US.MNQ.Z26"


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self._received = [
            "{}" + RECORD_SEPARATOR,
            json.dumps(
                {
                    "type": 1,
                    "target": "GatewayUserAccount",
                    "arguments": [{"id": 123, "balance": 50000}],
                }
            )
            + RECORD_SEPARATOR,
        ]

    async def send(self, value: str) -> None:
        self.sent.append(value)

    async def recv(self) -> str:
        return self._received.pop(0)

    def __aiter__(self) -> "FakeWebSocket":
        return self

    async def __anext__(self) -> str:
        if not self._received:
            raise StopAsyncIteration
        return self._received.pop(0)

    async def close(self) -> None:
        return None


class FakeWebSocketContext:
    def __init__(self, socket: FakeWebSocket, events: list[str]) -> None:
        self.socket = socket
        self.events = events

    async def __aenter__(self) -> FakeWebSocket:
        self.events.append("connected")
        return self.socket

    async def __aexit__(self, *args: object) -> None:
        return None


@pytest.mark.asyncio
async def test_signalr_reconciles_before_resubscribe_and_dispatches_events() -> None:
    socket = FakeWebSocket()
    sequence: list[str] = []
    received: list[tuple[str, list[Any]]] = []

    async def reconcile() -> None:
        sequence.append("reconciled")

    async def handler(target: str, arguments: list[Any]) -> None:
        received.append((target, arguments))

    def connect(url: str, **kwargs: object) -> FakeWebSocketContext:
        assert url.endswith("?access_token=jwt-token")
        assert kwargs["open_timeout"] == 10
        return FakeWebSocketContext(socket, sequence)

    connection = ProjectXSignalRConnection(
        hub_url="https://rtc.topstepx.test/hubs/user",
        token_factory=lambda: "jwt-token",
        subscriptions=lambda: [("SubscribeAccounts", []), ("SubscribeOrders", [123])],
        event_handler=handler,
        reconnect_handler=reconcile,
        websocket_connect=connect,
    )

    await connection._connect_and_consume(reconnected=True)

    assert sequence == ["connected", "reconciled"]
    frames = [json.loads(value.removesuffix(RECORD_SEPARATOR)) for value in socket.sent]
    assert frames[0] == {"protocol": "json", "version": 1}
    assert [frame.get("target") for frame in frames[1:]] == [
        "SubscribeAccounts",
        "SubscribeOrders",
    ]
    assert received == [("GatewayUserAccount", [{"id": 123, "balance": 50000}])]


@pytest.mark.asyncio
async def test_gateway_refreshes_token_before_24_hour_expiry() -> None:
    now = [datetime(2026, 7, 21, tzinfo=UTC)]
    responses = base_responses()
    responses["/api/Auth/loginKey"] = [success(token="first"), success(token="second")]
    transport = FakeTransport(responses)
    client = ProjectXGatewayClient(
        client_settings(), transport=transport, clock=lambda: now[0]
    )

    assert await client.authenticate() == "first"
    now[0] += timedelta(hours=23)
    assert await client.authenticate() == "second"
    assert client.call_counts["auth"] == 2


@pytest.mark.asyncio
async def test_authentication_has_one_actual_refresh_deadline_and_change_notification():
    import asyncio
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 10, 16, tzinfo=timezone.utc)
    responses = base_responses()
    responses['/api/Auth/loginKey'] *= 2
    client = ProjectXGatewayClient(client_settings(), transport=FakeTransport(responses), clock=lambda: now)
    changed = client.authentication_changed
    assert client.authentication_refresh_delay is None
    await client.authenticate()
    assert changed.is_set()
    assert client.authentication_refresh_delay == 23 * 3600
    current = client.authentication_changed
    await client.authenticate()
    assert not current.is_set()
    now += timedelta(hours=23)
    assert client.authentication_refresh_delay == 0
    await client.authenticate()
    assert current.is_set()
    assert client.call_counts['auth'] == 2
    await client.close()


@pytest.mark.asyncio
async def test_signalr_business_refusal_is_not_a_reconnect_timer():
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.broker.errors import BrokerContractError
    connection = ProjectXSignalRConnection(hub_url='wss://isolated.invalid', token_factory=lambda: 'synthetic',
        subscriptions=lambda: [], event_handler=AsyncMock(), reconnect_handler=AsyncMock())
    connection._connect_and_consume = AsyncMock(side_effect=BrokerContractError('not permitted'))
    await connection._run()
    connection._connect_and_consume.assert_awaited_once()
