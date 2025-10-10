"""Asynchronous connection manager for the Interactive Brokers gateway."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress

from .config import GatewayEndpoint, IBSettings
from .errors import GatewayUnavailableError
from .registry import SessionRegistry
from .states import ConnectionState
from .types import IBClient

LOGGER = logging.getLogger(__name__)


class IBConnectionManager:
    """Manage the lifecycle of an IB API client and provide reconnection logic."""

    def __init__(
        self,
        settings: IBSettings,
        *,
        client_factory: Callable[[], IBClient],
        registry: SessionRegistry | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        if not list(settings.iter_hosts()):
            raise GatewayUnavailableError("No IB Gateway hosts configured")

        self._settings = settings
        self._client_factory = client_factory
        self._registry = registry or SessionRegistry(settings.gateway.client_id_base)
        self._loop = loop or asyncio.get_event_loop()

        self._state = ConnectionState.IDLE
        self._state_watchers: set[Callable[[ConnectionState, ConnectionState], None]] = set()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._disconnect_event = asyncio.Event()

        self._client: IBClient | None = None
        self._current_endpoint: GatewayEndpoint | None = None

    @property
    def state(self) -> ConnectionState:
        return self._state

    @property
    def current_endpoint(self) -> GatewayEndpoint | None:
        return self._current_endpoint

    @property
    def client(self) -> IBClient | None:
        return self._client

    @property
    def registry(self) -> SessionRegistry:
        """Return the session registry associated with the manager."""

        return self._registry

    def add_state_listener(self, listener: Callable[[ConnectionState, ConnectionState], None]) -> None:
        """Register a callback invoked whenever the state changes."""

        self._state_watchers.add(listener)

    def remove_state_listener(self, listener: Callable[[ConnectionState, ConnectionState], None]) -> None:
        self._state_watchers.discard(listener)

    async def start(self) -> None:
        """Start the background connection loop."""

        if self._task and not self._task.done():
            return

        self._stop_event.clear()
        self._transition(ConnectionState.IDLE)
        self._task = self._loop.create_task(self._run(), name="ib-connection-loop")

    async def stop(self) -> None:
        """Stop the background connection loop and close the active client."""

        self._stop_event.set()
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

        await self._disconnect_client()
        self._transition(ConnectionState.STOPPED)

    def notify_disconnect(self) -> None:
        """Signal that the underlying client detected a disconnect."""

        self._disconnect_event.set()

    async def wait_until_ready(self, *, timeout: float | None = None) -> IBClient:
        """Block until the manager reaches ``READY`` and return the active client."""

        if self._state == ConnectionState.READY and self._client is not None:
            return self._client

        if self._state in {ConnectionState.FAILED, ConnectionState.STOPPED}:
            raise GatewayUnavailableError(
                f"Cannot wait for readiness while manager is in state {self._state.name}"
            )

        future: asyncio.Future[IBClient] = self._loop.create_future()

        def listener(_previous: ConnectionState, new: ConnectionState) -> None:
            if new == ConnectionState.READY and self._client is not None:
                if not future.done():
                    future.set_result(self._client)
            elif new in {ConnectionState.FAILED, ConnectionState.STOPPED}:
                if not future.done():
                    future.set_exception(
                        GatewayUnavailableError(
                            f"Connection manager transitioned to state {new.name} while waiting for readiness"
                        )
                    )

        self.add_state_listener(listener)
        try:
            if timeout is None:
                client = await future
            else:
                client = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as exc:  # pragma: no cover - defensive
            raise GatewayUnavailableError("Timed out waiting for IB connection readiness") from exc
        finally:
            self.remove_state_listener(listener)

        if client is None:  # pragma: no cover - safety guard
            raise GatewayUnavailableError("Connection manager reached READY state without an active client")

        return client

    async def _run(self) -> None:
        attempt = 0
        hosts = list(self._settings.iter_hosts())
        while not self._stop_event.is_set():
            attempt += 1
            connected = await self._attempt_connect_cycle(hosts=hosts, attempt=attempt)
            if connected:
                await self._monitor_connection()
                attempt = 0
                continue

            if not self._settings.reconnect.enabled or attempt >= self._settings.reconnect.max_attempts:
                self._transition(ConnectionState.FAILED)
                await self._wait_until_stopped()
                return

            wait_time = self._compute_backoff(attempt)
            LOGGER.warning(
                "IB gateway connection failed (attempt %s), retrying in %.1fs", attempt, wait_time
            )
            self._transition(ConnectionState.RECONNECTING)
            await self._wait_with_stop(wait_time)

    async def _attempt_connect_cycle(self, *, hosts: list[GatewayEndpoint], attempt: int) -> bool:
        """Iterate over all configured hosts attempting to establish a connection."""

        for endpoint in hosts:
            if self._stop_event.is_set():
                return False

            success = await self._connect_endpoint(endpoint=endpoint, attempt=attempt)
            if success:
                return True

        LOGGER.error("All configured IB Gateway hosts failed during attempt %s", attempt)
        return False

    async def _connect_endpoint(self, *, endpoint: GatewayEndpoint, attempt: int) -> bool:
        """Attempt to connect to a specific host."""

        await self._disconnect_client()
        self._transition(ConnectionState.CONNECTING)
        self._registry.record_connection_event(
            host=endpoint.host,
            port=endpoint.port,
            state=ConnectionState.CONNECTING,
            attempt=attempt,
        )

        client = self._client_factory()
        try:
            await asyncio.wait_for(
                client.connect(
                    endpoint.host,
                    endpoint.port,
                    self._registry.manager_client_id,
                    timeout=self._settings.gateway.connect_timeout,
                ),
                timeout=self._settings.gateway.connect_timeout,
            )
        except Exception as exc:  # pragma: no cover - surfaced via tests
            LOGGER.exception(
                "Failed to connect to IB Gateway %s:%s: %s", endpoint.host, endpoint.port, exc
            )
            self._registry.record_connection_event(
                host=endpoint.host,
                port=endpoint.port,
                state=ConnectionState.FAILED,
                attempt=attempt,
                detail=str(exc),
            )
            return False

        self._client = client
        self._current_endpoint = endpoint
        self._disconnect_event.clear()
        self._registry.record_connection_event(
            host=endpoint.host,
            port=endpoint.port,
            state=ConnectionState.READY,
            attempt=attempt,
        )
        self._transition(ConnectionState.READY)
        LOGGER.info(
            "Connected to IB Gateway %s:%s (client_id=%s)",
            endpoint.host,
            endpoint.port,
            self._registry.manager_client_id,
        )
        return True

    async def _monitor_connection(self) -> None:
        """Wait for either an explicit disconnect or stop request."""

        read_timeout = max(self._settings.gateway.read_timeout, 1.0)
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._disconnect_event.wait(), timeout=read_timeout)
            except asyncio.TimeoutError:
                if self._client and not self._client.is_connected():
                    LOGGER.warning("IB client reported disconnected state during heartbeat check")
                    break
                continue
            else:
                break

        if self._stop_event.is_set():
            return

        endpoint = self._current_endpoint
        if endpoint is not None:
            self._registry.record_connection_event(
                host=endpoint.host,
                port=endpoint.port,
                state=ConnectionState.RECONNECTING,
                attempt=0,
                detail="connection lost",
            )

    async def _disconnect_client(self) -> None:
        if not self._client:
            return

        client = self._client
        self._client = None
        self._current_endpoint = None
        with suppress(Exception):
            await asyncio.wait_for(client.disconnect(), timeout=self._settings.gateway.connect_timeout)
        self._disconnect_event.clear()

    def _transition(self, state: ConnectionState) -> None:
        if state == self._state:
            return

        previous = self._state
        self._state = state
        for listener in list(self._state_watchers):
            try:
                listener(previous, state)
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("State listener raised an exception")

    def _compute_backoff(self, attempt: int) -> float:
        base = self._settings.reconnect.backoff_initial
        maximum = self._settings.reconnect.backoff_max
        return min(base * (2 ** (attempt - 1)), maximum)

    async def _wait_with_stop(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            return

    async def _wait_until_stopped(self) -> None:
        if self._stop_event.is_set():
            return

        await self._stop_event.wait()
