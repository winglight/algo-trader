"""Strict ProjectX REST and SignalR clients used by provider-backed modes."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable, Mapping, Protocol
from urllib.parse import quote

import httpx

from ati_shared_sdk.common.broker.errors import (
    BrokerConnectionError,
    BrokerContractError,
    BrokerOrderError,
)


LOGGER = logging.getLogger(__name__)

RECORD_SEPARATOR = "\x1e"
MNQ_SYMBOL_ID = "F.US.MNQ"


class ProjectXTransport(Protocol):
    async def post(
        self,
        path: str,
        *,
        json_body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> Mapping[str, Any]: ...

    async def close(self) -> None: ...


class HttpxProjectXTransport:
    def __init__(self, base_url: str, *, timeout_seconds: float = 15.0) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds),
            headers={"Accept": "text/plain", "Content-Type": "application/json"},
        )

    async def post(
        self,
        path: str,
        *,
        json_body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> Mapping[str, Any]:
        try:
            response = await self._client.post(path, json=dict(json_body), headers=dict(headers))
        except httpx.HTTPError as exc:
            raise BrokerConnectionError(
                "ProjectX REST request failed",
                details={"operation": path, "errorType": type(exc).__name__},
            ) from exc
        if response.status_code == 429:
            raise BrokerConnectionError(
                "ProjectX REST rate limit exceeded",
                details={
                    "operation": path,
                    "statusCode": 429,
                    "retryAfter": response.headers.get("retry-after"),
                },
            )
        if response.status_code in {401, 403}:
            raise ProjectXAuthenticationError(
                "ProjectX authentication was rejected",
                details={"operation": path, "statusCode": response.status_code},
            )
        if 400 <= response.status_code < 500:
            try:
                payload = response.json()
            except ValueError as exc:
                raise BrokerContractError(
                    "ProjectX REST rejection response is not JSON"
                ) from exc
            if not isinstance(payload, Mapping):
                raise BrokerContractError(
                    "ProjectX REST rejection response must be an object"
                )
            return payload
        if response.status_code >= 500:
            raise BrokerConnectionError(
                "ProjectX REST request returned an error",
                details={"operation": path, "statusCode": response.status_code},
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise BrokerContractError("ProjectX REST response is not JSON") from exc
        if not isinstance(payload, Mapping):
            raise BrokerContractError("ProjectX REST response must be an object")
        return payload

    async def close(self) -> None:
        await self._client.aclose()


class ProjectXAuthenticationError(BrokerConnectionError):
    pass


class ProjectXGatewayClient:
    """Authenticated ProjectX read model with explicit account/contract selection."""

    def __init__(
        self,
        settings: Mapping[str, Any],
        *,
        transport: ProjectXTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.username = str(settings.get("username") or "").strip()
        self.api_key = str(settings.get("api_key") or "").strip()
        self.base_url = str(settings.get("api_base_url") or "").strip().rstrip("/")
        self.account_selector = str(settings.get("account") or "").strip()
        self.active_contract_id = str(settings.get("active_contract_id") or "").strip() or None
        self.live = bool(settings.get("live", False))
        if not self.username or not self.api_key or not self.base_url:
            raise ValueError("ProjectX username, API key and base URL are required")
        self._transport = transport or HttpxProjectXTransport(
            self.base_url,
            timeout_seconds=float(settings.get("request_timeout_seconds") or 15.0),
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self._token: str | None = None
        self._authenticated_at: datetime | None = None
        self.authentication_changed = asyncio.Event()
        self._account: dict[str, Any] | None = None
        self._contract: dict[str, Any] | None = None
        self.call_counts: dict[str, int] = defaultdict(int)
        self._auth_lock = asyncio.Lock()

    @property
    def token(self) -> str:
        if not self._token:
            raise ProjectXAuthenticationError("ProjectX client is not authenticated")
        return self._token

    @property
    def selected_account(self) -> dict[str, Any]:
        if self._account is None:
            raise BrokerContractError("ProjectX account has not been selected")
        return dict(self._account)

    @property
    def selected_contract(self) -> dict[str, Any]:
        if self._contract is None:
            raise BrokerContractError("ProjectX MNQ contract has not been resolved")
        return dict(self._contract)

    @property
    def authentication_refresh_delay(self) -> float | None:
        if self._authenticated_at is None:
            return None
        deadline = self._authenticated_at + timedelta(hours=23)
        return max(0.0, (deadline - self._now()).total_seconds())

    async def authenticate(self, *, force: bool = False) -> str:
        async with self._auth_lock:
            now = self._now()
            if (
                not force
                and self._token
                and self._authenticated_at
                and now - self._authenticated_at < timedelta(hours=23)
            ):
                return self._token
            self.call_counts["auth"] += 1
            payload = await self._transport.post(
                "/api/Auth/loginKey",
                json_body={"userName": self.username, "apiKey": self.api_key},
                headers={},
            )
            self._assert_success(payload, operation="Auth/loginKey")
            token = str(payload.get("token") or "").strip()
            if not token:
                raise BrokerContractError("ProjectX authentication response has no token")
            self._token = token
            self._authenticated_at = now
            changed, self.authentication_changed = self.authentication_changed, asyncio.Event()
            changed.set()
            return token

    async def search_accounts(self) -> list[dict[str, Any]]:
        payload = await self._post_read(
            "/api/Account/search",
            {"onlyActiveAccounts": True},
            category="account",
        )
        return self._object_list(payload, "accounts")

    async def select_account(self) -> dict[str, Any]:
        if not self.account_selector:
            raise BrokerContractError(
                "ProjectX account selector is required for account operations"
            )
        accounts = [
            item
            for item in await self.search_accounts()
            if item.get("isVisible") is not False
        ]
        selector = self.account_selector
        matches = [
            item
            for item in accounts
            if str(item.get("id")) == selector or str(item.get("name") or "") == selector
        ]
        if len(matches) != 1:
            raise BrokerContractError(
                f"ProjectX account selector matched {len(matches)} accounts; exactly one is required"
            )
        self._account = matches[0]
        return dict(matches[0])

    async def available_contracts(self) -> list[dict[str, Any]]:
        payload = await self._post_read(
            "/api/Contract/available",
            {"live": self.live},
            category="contract",
        )
        return self._object_list(payload, "contracts")

    async def resolve_mnq_contract(self) -> dict[str, Any]:
        candidates = [
            item
            for item in await self.available_contracts()
            if str(item.get("symbolId") or "") == MNQ_SYMBOL_ID
            and item.get("activeContract") is True
            and str(item.get("name") or "").upper().startswith("MNQ")
        ]
        if self.active_contract_id:
            candidates = [
                item for item in candidates if str(item.get("id") or "") == self.active_contract_id
            ]
        if len(candidates) != 1:
            raise BrokerContractError(
                f"ProjectX active MNQ contract resolution returned {len(candidates)} matches"
            )
        contract = candidates[0]
        if float(contract.get("tickSize") or 0) != 0.25 or float(contract.get("tickValue") or 0) != 0.5:
            raise BrokerContractError("ProjectX MNQ contract tick metadata is unexpected")
        self._contract = contract
        return dict(contract)

    async def open_positions(self) -> list[dict[str, Any]]:
        payload = await self._post_read(
            "/api/Position/searchOpen",
            {"accountId": self._account_id()},
            category="position",
        )
        return self._object_list(payload, "positions")

    async def open_orders(self) -> list[dict[str, Any]]:
        payload = await self._post_read(
            "/api/Order/searchOpen",
            {"accountId": self._account_id()},
            category="order",
        )
        return self._object_list(payload, "orders")

    async def orders(self, *, start: datetime, end: datetime | None = None) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "accountId": self._account_id(),
            "startTimestamp": self._utc_text(start),
        }
        if end is not None:
            body["endTimestamp"] = self._utc_text(end)
        payload = await self._post_read("/api/Order/search", body, category="order")
        return self._object_list(payload, "orders")

    async def trades(self, *, start: datetime, end: datetime | None = None) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "accountId": self._account_id(),
            "startTimestamp": self._utc_text(start),
        }
        if end is not None:
            body["endTimestamp"] = self._utc_text(end)
        payload = await self._post_read("/api/Trade/search", body, category="trade")
        return self._object_list(payload, "trades")

    async def bars(
        self,
        *,
        start: datetime,
        end: datetime,
        unit: int,
        unit_number: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        payload = await self._post_read(
            "/api/History/retrieveBars",
            {
                "contractId": str(self.selected_contract["id"]),
                "live": self.live,
                "startTime": self._utc_text(start),
                "endTime": self._utc_text(end),
                "unit": unit,
                "unitNumber": unit_number,
                "limit": min(max(1, int(limit)), 20_000),
                "includePartialBar": False,
            },
            category="history",
        )
        return self._object_list(payload, "bars")

    async def place_order(self, order: Mapping[str, Any]) -> int:
        payload = await self._post_mutation(
            "/api/Order/place", order, category="order_mutation"
        )
        try:
            return int(payload["orderId"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BrokerContractError("ProjectX place response has no numeric orderId") from exc

    async def cancel_order(self, order_id: int) -> None:
        await self._post_mutation(
            "/api/Order/cancel",
            {"accountId": self._account_id(), "orderId": int(order_id)},
            category="order_mutation",
        )

    async def modify_order(
        self,
        order_id: int,
        *,
        size: int | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
        trail_price: float | None = None,
    ) -> None:
        await self._post_mutation(
            "/api/Order/modify",
            {
                "accountId": self._account_id(),
                "orderId": int(order_id),
                "size": size,
                "limitPrice": limit_price,
                "stopPrice": stop_price,
                "trailPrice": trail_price,
            },
            category="order_mutation",
        )

    async def close_contract(self) -> None:
        await self._post_mutation(
            "/api/Position/closeContract",
            {
                "accountId": self._account_id(),
                "contractId": str(self.selected_contract["id"]),
            },
            category="position_mutation",
        )

    async def partial_close_contract(self, size: int) -> None:
        await self._post_mutation(
            "/api/Position/partialCloseContract",
            {
                "accountId": self._account_id(),
                "contractId": str(self.selected_contract["id"]),
                "size": int(size),
            },
            category="position_mutation",
        )

    async def close(self) -> None:
        await self._transport.close()
        self._token = None

    async def _post_read(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        category: str,
    ) -> Mapping[str, Any]:
        await self.authenticate()
        self.call_counts[category] += 1
        try:
            payload = await self._transport.post(
                path,
                json_body=body,
                headers={"Authorization": f"Bearer {self.token}"},
            )
        except ProjectXAuthenticationError:
            await self.authenticate(force=True)
            self.call_counts[category] += 1
            payload = await self._transport.post(
                path,
                json_body=body,
                headers={"Authorization": f"Bearer {self.token}"},
            )
        self._assert_success(payload, operation=path)
        return payload

    async def _post_mutation(
        self,
        path: str,
        body: Mapping[str, Any],
        *,
        category: str,
    ) -> Mapping[str, Any]:
        """Send a mutation exactly once; callers reconcile uncertain outcomes."""

        await self.authenticate()
        self.call_counts[category] += 1
        payload = await self._transport.post(
            path,
            json_body=body,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self._assert_success(payload, operation=path, mutation=True)
        return payload

    def _account_id(self) -> int:
        try:
            return int(self.selected_account["id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BrokerContractError("ProjectX selected account has no numeric id") from exc

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @staticmethod
    def _assert_success(
        payload: Mapping[str, Any], *, operation: str, mutation: bool = False
    ) -> None:
        if payload.get("success") is not True or int(payload.get("errorCode") or 0) != 0:
            details = {
                "operation": operation,
                "errorCode": payload.get("errorCode"),
                "errorMessage": payload.get("errorMessage"),
            }
            if mutation:
                raise BrokerOrderError(
                    "ProjectX operation was rejected",
                    code="provider_operation_rejected",
                    details=details,
                )
            raise BrokerContractError(
                "ProjectX operation was rejected", details=details
            )

    @staticmethod
    def _object_list(payload: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
        value = payload.get(key)
        if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
            raise BrokerContractError(f"ProjectX response field {key} must be an object list")
        return [dict(item) for item in value]

    @staticmethod
    def _utc_text(value: datetime) -> str:
        normalized = value if value.tzinfo else value.replace(tzinfo=UTC)
        return normalized.astimezone(UTC).isoformat().replace("+00:00", "Z")


RealtimeHandler = Callable[[str, list[Any]], Awaitable[None]]


class ProjectXSignalRConnection:
    """Minimal JSON SignalR-over-WebSocket client with bounded reconnect."""

    def __init__(
        self,
        *,
        hub_url: str,
        token_factory: Callable[[], str],
        subscriptions: Callable[[], list[tuple[str, list[Any]]]],
        event_handler: RealtimeHandler,
        reconnect_handler: Callable[[], Awaitable[None]],
        websocket_connect: Callable[..., Any] | None = None,
        state_handler: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._hub_url = hub_url.rstrip("/")
        self._token_factory = token_factory
        self._subscriptions = subscriptions
        self._event_handler = event_handler
        self._reconnect_handler = reconnect_handler
        self._websocket_connect = websocket_connect
        self._state_handler = state_handler
        self._stop = asyncio.Event()
        self._connected = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._socket: Any | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._connected.clear()
            self._task = asyncio.create_task(self._run(), name="projectx-signalr")
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=10.0)
        except asyncio.TimeoutError as exc:
            raise BrokerConnectionError("ProjectX SignalR connection timed out") from exc

    async def close(self) -> None:
        self._stop.set()
        self._connected.clear()
        if self._socket is not None:
            await self._socket.close()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._connect_and_consume(reconnected=attempt > 0)
                attempt = max(1, attempt + 1)
                await asyncio.sleep(min(30.0, 0.5 * (2 ** min(attempt, 6))))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected.clear()
                if self._state_handler is not None:
                    await self._state_handler("disconnected")
                from algo_trader_broker_sdk.errors import is_transport_failure
                from websockets.exceptions import ConnectionClosed
                if not (is_transport_failure(exc) or isinstance(exc, (httpx.TransportError, ConnectionClosed))):
                    LOGGER.warning("ProjectX stream awaits a source change after %s", type(exc).__name__)
                    return
                attempt += 1
                await asyncio.sleep(min(30.0, 0.5 * (2 ** min(attempt, 6))))

    async def _connect_and_consume(self, *, reconnected: bool) -> None:
        connector = self._websocket_connect
        if connector is None:
            import websockets

            connector = websockets.connect
        url = f"{self._hub_url}?access_token={quote(self._token_factory(), safe='')}"
        async with connector(url, open_timeout=10, close_timeout=5) as socket:
            self._socket = socket
            await socket.send(json.dumps({"protocol": "json", "version": 1}) + RECORD_SEPARATOR)
            handshake = await socket.recv()
            if not str(handshake).endswith(RECORD_SEPARATOR):
                raise BrokerContractError("ProjectX SignalR handshake is malformed")
            if reconnected:
                await self._reconnect_handler()
            invocation_id = 0
            for target, arguments in self._subscriptions():
                invocation_id += 1
                await socket.send(
                    json.dumps(
                        {
                            "type": 1,
                            "target": target,
                            "arguments": arguments,
                            "invocationId": str(invocation_id),
                        },
                        separators=(",", ":"),
                    )
                    + RECORD_SEPARATOR
                )
            self._connected.set()
            if self._state_handler is not None:
                await self._state_handler("connected")
            async for raw in socket:
                for frame in str(raw).split(RECORD_SEPARATOR):
                    if not frame:
                        continue
                    payload = json.loads(frame)
                    if payload.get("type") == 6:
                        continue
                    if payload.get("type") == 7:
                        raise BrokerConnectionError("ProjectX SignalR server closed the stream")
                    target = str(payload.get("target") or "")
                    arguments = payload.get("arguments")
                    if payload.get("type") == 1 and target and isinstance(arguments, list):
                        await self._event_handler(target, arguments)
        self._socket = None
        self._connected.clear()
