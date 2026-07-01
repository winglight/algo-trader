from __future__ import annotations

import pytest

from src.broker_adapters.ibkr_paper.adapter import IBKRPaperAdapter
from src.common.broker.dto import OptionOrderRequest
from src.common.broker.errors import BrokerCapabilityError


class FakeIBClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.trade_handler = None
        self.position_handler = None
        self.connection_listeners = []
        self.resub_tasks = []

    async def connect(self) -> None:
        self.calls.append(("connect", None))

    async def disconnect(self, reason: str | None = None) -> None:
        self.calls.append(("disconnect", reason))

    async def reconnect(self, *, reason: str | None = None) -> None:
        self.calls.append(("reconnect", reason))

    async def ensure_connected(self) -> None:
        self.calls.append(("ensure_connected", None))

    def connection_state_snapshot(self) -> dict[str, object]:
        return {
            "connected": True,
            "connected_since": None,
            "reconnect_reason": None,
            "host": "127.0.0.1",
            "port": 4002,
            "client_id": 40,
        }

    def set_trade_update_handler(self, handler) -> None:
        self.trade_handler = handler

    def set_position_update_handler(self, handler) -> None:
        self.position_handler = handler

    def add_connection_listener(self, listener) -> None:
        self.connection_listeners.append(listener)

    def remove_connection_listener(self, listener) -> None:
        self.connection_listeners.remove(listener)

    def add_resub_task(self, coro_factory) -> None:
        self.resub_tasks.append(coro_factory)

    async def get_account_summary(self, account: str | None = None) -> list[object]:
        self.calls.append(("get_account_summary", account))
        return []

    async def get_account_pnl(self, account=None, *, model_code=None, timeout=5.0):
        self.calls.append(("get_account_pnl", (account, model_code, timeout)))
        return {"daily": 1.0}

    async def get_positions(self) -> list[object]:
        self.calls.append(("get_positions", None))
        return []

    async def cancel_order(self, order_id) -> None:
        self.calls.append(("cancel_order", order_id))

    async def request_open_orders(self) -> list[object]:
        self.calls.append(("request_open_orders", None))
        return []

    async def request_executions(self, since=None) -> list[object]:
        self.calls.append(("request_executions", since))
        return []

    async def request_completed_orders(self) -> list[object]:
        self.calls.append(("request_completed_orders", None))
        return []

    async def request_scanner_parameters(self) -> str:
        self.calls.append(("request_scanner_parameters", None))
        return "<ScannerParameters/>"

    async def request_scanner_data(self, payload, *, tag_filters=None, stream_seconds=None):
        self.calls.append(("request_scanner_data", (payload, tag_filters, stream_seconds)))
        return [{"symbol": "AAPL"}]


class FakeSupervisor:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_ibkr_paper_adapter_delegates_lifecycle_and_account_calls() -> None:
    client = FakeIBClient()
    supervisor = FakeSupervisor()
    adapter = IBKRPaperAdapter({}, client=client, supervisor=supervisor)

    await adapter.start()
    await adapter.connect()
    await adapter.get_account_summary("DU123")
    await adapter.get_account_pnl("DU123", model_code="M", timeout=1.5)
    await adapter.cancel_order(42)
    await adapter.close()

    assert supervisor.started is True
    assert supervisor.stopped is True
    assert ("connect", None) in client.calls
    assert ("get_account_summary", "DU123") in client.calls
    assert ("get_account_pnl", ("DU123", "M", 1.5)) in client.calls
    assert ("cancel_order", 42) in client.calls


def test_ibkr_paper_adapter_manifest_excludes_dom_and_options() -> None:
    adapter = IBKRPaperAdapter({}, client=FakeIBClient(), supervisor=FakeSupervisor())

    manifest = adapter.manifest()
    capabilities = manifest.capabilities

    assert manifest.adapter_id == "ibkr_paper"
    assert capabilities.environment == "PAPER"
    assert "dom" not in capabilities.market_data_streams
    assert capabilities.supports_options is False


def test_ibkr_paper_adapter_delegates_event_registration() -> None:
    client = FakeIBClient()
    adapter = IBKRPaperAdapter({}, client=client, supervisor=FakeSupervisor())

    trade_handler = object()
    position_handler = object()
    listener = lambda state, payload: None
    resub = lambda: None

    adapter.set_trade_update_handler(trade_handler)  # type: ignore[arg-type]
    adapter.set_position_update_handler(position_handler)  # type: ignore[arg-type]
    adapter.add_connection_listener(listener)
    adapter.add_resub_task(resub)  # type: ignore[arg-type]
    adapter.remove_connection_listener(listener)

    assert client.trade_handler is trade_handler
    assert client.position_handler is position_handler
    assert client.connection_listeners == []
    assert client.resub_tasks == [resub]


@pytest.mark.asyncio
async def test_ibkr_paper_adapter_rejects_options_and_dom_without_delegation() -> None:
    client = FakeIBClient()
    adapter = IBKRPaperAdapter({}, client=client, supervisor=FakeSupervisor())

    with pytest.raises(BrokerCapabilityError) as option_exc:
        await adapter.place_option_order(
            OptionOrderRequest(
                symbol="AAPL",
                side="BUY",
                quantity=1,
                order_type="MKT",
            )
        )
    with pytest.raises(BrokerCapabilityError) as dom_exc:
        await adapter.stream_market_depth({"symbol": "AAPL"})

    assert option_exc.value.code == "options_trading_not_supported"
    assert dom_exc.value.code == "dom_not_supported"
    assert client.calls == []
