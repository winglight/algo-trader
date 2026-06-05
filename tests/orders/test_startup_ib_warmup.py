from __future__ import annotations

import asyncio

import pytest

from src.orders.config import OrdersServiceSettings
from src.orders.service import OrderExecutionService


class _Client:
    def __init__(self) -> None:
        self.trade_update_handler = None
        self.connection_listeners = []

    def set_trade_update_handler(self, handler) -> None:
        self.trade_update_handler = handler

    def add_connection_listener(self, listener) -> None:
        self.connection_listeners.append(listener)

    def remove_connection_listener(self, listener) -> None:
        self.connection_listeners.remove(listener)


class _Supervisor:
    def __init__(self, client: _Client) -> None:
        self.client = client
        self.ensure_client_called = False

    def get_client(self) -> _Client:
        return self.client

    async def ensure_client(self) -> _Client:
        self.ensure_client_called = True
        return self.client


@pytest.mark.asyncio
async def test_orders_ib_warmup_does_not_start_supervisor_connection_loop() -> None:
    client = _Client()
    supervisor = _Supervisor(client)
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_supervisor=supervisor,  # type: ignore[arg-type]
    )

    await service._warmup_ib_client()

    assert service._ib_client is client
    assert client.trade_update_handler == service.handle_trade_update
    assert client.connection_listeners == [service._handle_ib_connection_state]
    assert supervisor.ensure_client_called is False


@pytest.mark.asyncio
async def test_orders_schedules_broker_sync_after_ib_1102_restore() -> None:
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    scheduled: list[tuple[str, str | None]] = []

    async def _start_sync(**kwargs):
        scheduled.append((kwargs["trigger"], kwargs.get("request_id")))
        return "job-1", True

    service.start_manual_sync_with_broker = _start_sync  # type: ignore[method-assign]

    service._handle_ib_connection_state(
        "restored",
        {
            "reconnect_reason": "ib_error_1102",
            "code": 1102,
        },
    )
    await asyncio.sleep(0)

    assert scheduled == [("ib_connectivity_restored", "1102")]
