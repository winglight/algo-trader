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
async def test_orders_runs_broker_reconcile_after_ib_1102_restore() -> None:
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    calls: list[dict[str, object]] = []

    async def _sync(**kwargs):
        calls.append(dict(kwargs))
        return []

    service.sync_with_broker = _sync  # type: ignore[method-assign]

    service._handle_ib_connection_state(
        "restored",
        {
            "reconnect_reason": "ib_error_1102",
            "code": 1102,
        },
    )
    await asyncio.sleep(0)

    assert len(calls) == 1
    assert calls[0]["lookback"].total_seconds() == 300
    assert calls[0]["match_window"].total_seconds() == 1200


@pytest.mark.asyncio
async def test_orders_runs_broker_reconcile_after_stale_connection_restore() -> None:
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    calls: list[dict[str, object]] = []

    async def _sync(**kwargs):
        calls.append(dict(kwargs))
        return []

    service.sync_with_broker = _sync  # type: ignore[method-assign]

    service._handle_ib_connection_state(
        "restored",
        {
            "reconnect_reason": "stale_connection",
        },
    )
    await asyncio.sleep(0)

    assert len(calls) == 1
    assert calls[0]["lookback"].total_seconds() == 300
    assert calls[0]["match_window"].total_seconds() == 1200


@pytest.mark.asyncio
async def test_orders_connection_state_failure_enters_gateway_recovery() -> None:
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    captured: list[tuple[str, str]] = []

    async def _handle_failure(exc: Exception, *, context: str) -> None:
        captured.append((str(exc), context))

    service._handle_ib_gateway_failure = _handle_failure  # type: ignore[method-assign]

    service._handle_ib_connection_state(
        "reconnecting",
        {
            "reconnect_reason": "ib_error_1100",
            "code": 1100,
        },
    )
    await asyncio.sleep(0)

    assert captured == [
        (
            "Broker runner connection state reconnecting: ib_error_1100",
            "connection_state:reconnecting:ib_error_1100",
        )
    ]


def test_orders_ib_gateway_restart_threshold_allows_zero_pending_orders() -> None:
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(
            ib_gateway_auto_restart_pending_order_threshold=0
        ),
    )

    assert service._ib_gateway_auto_restart_pending_order_threshold == 0
