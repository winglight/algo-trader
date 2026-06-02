from __future__ import annotations

import pytest

from src.orders.config import OrdersServiceSettings
from src.orders.service import OrderExecutionService


class _Client:
    def __init__(self) -> None:
        self.trade_update_handler = None

    def set_trade_update_handler(self, handler) -> None:
        self.trade_update_handler = handler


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
    assert supervisor.ensure_client_called is False
