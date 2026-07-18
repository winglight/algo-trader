from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.broker_adapters.ibkr_paper.adapter import IBKRPaperAdapter
from src.broker_adapters.sim import create_adapter
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.dto import StockOrderRequest, dataclass_to_payload


FIXTURE_ROOT = Path(__file__).with_name("fixtures")


def _fixture(name: str) -> Any:
    return json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("adapter_id", ["sim", "ibkr_paper"])
def test_adapter_manifest_matches_reviewed_golden_fixture(adapter_id: str) -> None:
    if adapter_id == "sim":
        adapter = create_adapter({})
    else:
        adapter = IBKRPaperAdapter({}, client=object(), supervisor=object())

    actual = dataclass_to_payload(adapter.manifest())

    assert actual == _fixture("adapter_manifests.json")[adapter_id]
    assert "dom" not in actual["capabilities"]["market_data_streams"]
    assert actual["capabilities"]["supports_options"] is False


@pytest.mark.asyncio
async def test_sim_trade_update_sequence_matches_reviewed_golden_fixture() -> None:
    adapter = create_adapter({"seed": 20260701})
    updates = []

    async def _record(update) -> None:  # noqa: ANN001
        updates.append(update)

    adapter.set_trade_update_handler(_record)
    await adapter.start()
    try:
        await adapter.place_stock_order(
            StockOrderRequest(
                symbol="AAPL",
                side="BUY",
                quantity=2,
                order_type="MKT",
                client_order_id="baseline-client-1",
            )
        )
    finally:
        await adapter.close()

    actual = [
        {
            "client_order_id": update.client_order_id,
            "filled": update.filled,
            "remaining": update.remaining,
            "source": update.message.get("source") if update.message else None,
            "status": update.status,
        }
        for update in updates
    ]

    assert actual == _fixture("sim_trade_update_sequence.json")


class _Resolver:
    @property
    def current(self):
        class _Current:
            base_url = "http://broker-runner"

            def channel(self, _key, default):  # noqa: ANN001
                return default

        return _Current()

    async def resolve(self):
        return self.current


class _RecordingClient(BrokerRunnerClient):
    def __init__(self) -> None:
        super().__init__(_Resolver())
        self.calls: list[tuple[str, str, dict[str, Any], float | None]] = []

    async def _get(self, path: str, *, params=None):  # noqa: ANN001
        self.calls.append(("GET", path, dict(params or {}), None))
        if path == "/broker/account/positions":
            return [
                {
                    "account": "SIM-001",
                    "contract_id": 1,
                    "symbol": "AAPL",
                    "sec_type": "STK",
                    "exchange": "SMART",
                    "currency": "USD",
                    "position": 2.0,
                    "avg_cost": 100.0,
                }
            ]
        raise AssertionError(f"unexpected GET {path}")

    async def _post(self, path: str, payload, *, timeout=None):  # noqa: ANN001
        body = dict(payload or {})
        self.calls.append(("POST", path, body, timeout))
        if path == "/broker/orders/stock":
            return {
                "adapter_id": "sim",
                "adapter_order_id": "101",
                "adapter_order_ref": "101",
                "adapter_metadata": {"schemaVersion": 1, "native": {}},
                "status": "Filled",
                "filled": 1.0,
                "remaining": 0.0,
                "avg_fill_price": 100.0,
                "contract": {"symbol": "AAPL", "secType": "STK"},
            }
        if path == "/broker/market/historical-bars":
            return [
                {
                    "time": "2026-07-01T14:30:00+00:00",
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "volume": 10.0,
                    "wap": 100.25,
                    "count": 3,
                }
            ]
        raise AssertionError(f"unexpected POST {path}")


@pytest.mark.asyncio
async def test_account_orders_and_market_data_use_stable_runner_contracts() -> None:
    client = _RecordingClient()

    positions = await client.get_positions()
    order = await client.place_stock_order(
        StockOrderRequest(symbol="AAPL", side="BUY", quantity=1, order_type="MKT")
    )
    bars = await client.get_historical_data(
        {"symbol": "AAPL", "secType": "STK"},
        duration="1 D",
        bar_size="1 min",
    )

    assert positions[0].symbol == "AAPL"
    assert order.adapter_id == "sim"
    assert order.adapter_order_id == "101"
    assert bars[0].close == 100.5
    assert [(method, path) for method, path, _, _ in client.calls] == [
        ("GET", "/broker/account/positions"),
        ("POST", "/broker/orders/stock"),
        ("POST", "/broker/market/historical-bars"),
    ]
    assert client.calls[-1][2]["duration"] == "1 D"
    assert client.calls[-1][2]["bar_size"] == "1 min"
