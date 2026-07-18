from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from src.broker_adapters.sim import create_adapter
from src.broker_runner.application import create_app
from ati_shared_sdk.common.broker.dto import FutureOrderRequest
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerConnectionError
from src.ib.exceptions import IBConnectionError, IBMarketDataError


class _FakeResolver:
    @property
    def current(self):
        class _Current:
            base_url = "http://broker-runner"

            def channel(self, _key, default):
                return default

        return _Current()

    async def resolve(self):
        return self.current


class _RecordingGetBrokerRunnerClient(BrokerRunnerClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gets = []

    async def _get(self, path, *, params=None):
        self.gets.append((path, dict(params or {})))
        return None


def test_broker_runner_sim_capabilities_exclude_dom() -> None:
    with TestClient(create_app()) as client:
        payload = client.get("/broker/capabilities").json()

    assert payload["adapter_name"] == "sim"
    assert "dom" not in payload["market_data_streams"]
    assert "historical_bars" in payload["market_data_streams"]


def test_account_summary_includes_exactly_one_active_adapter_identity() -> None:
    with TestClient(create_app()) as client:
        payload = client.get("/broker/account/summary").json()

    adapter_items = [item for item in payload if item["tag"] == "BrokerAdapterId"]
    assert adapter_items == [
        {
            "account": "SIM-001",
            "tag": "BrokerAdapterId",
            "value": "sim",
            "currency": "",
        }
    ]


def test_broker_runner_dom_returns_explicit_capability_error() -> None:
    with TestClient(create_app()) as client:
        response = client.post("/broker/streams/dom", json={"contract": {"symbol": "AAPL"}})

    assert response.status_code == 409
    assert response.json()["code"] == "dom_not_supported"


def test_client_preserves_dom_capability_error_code() -> None:
    response = httpx.Response(
        409,
        json={
            "code": "dom_not_supported",
            "message": "DOM strategies are deprecated and incompatible with broker runner v1",
            "details": {},
        },
    )

    with pytest.raises(BrokerCapabilityError) as exc_info:
        BrokerRunnerClient._handle_response(response)

    assert exc_info.value.code == "dom_not_supported"


def test_client_preserves_generic_capability_error_code() -> None:
    response = httpx.Response(
        409,
        json={
            "code": "broker_asset_class_not_supported",
            "message": "FUT is not supported",
            "details": {},
        },
    )

    with pytest.raises(BrokerCapabilityError) as exc_info:
        BrokerRunnerClient._handle_response(response)

    assert exc_info.value.code == "broker_asset_class_not_supported"


def test_readyz_reports_disconnected_adapter_as_not_ready() -> None:
    with TestClient(create_app()) as client:
        adapter = client.app.state.adapter
        adapter._connected = False
        response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["connection"]["connected"] is False


def test_client_preserves_broker_runner_service_unavailable() -> None:
    response = httpx.Response(
        503,
        json={
            "code": "broker_connection_error",
            "message": "IB contract qualification timed out",
            "details": {"operation": "stream_historical_bars"},
        },
    )

    with pytest.raises(BrokerConnectionError) as exc_info:
        BrokerRunnerClient._handle_response(response)

    assert exc_info.value.code == "broker_connection_error"
    assert exc_info.value.details["status_code"] == 503


def test_historical_bar_stream_broker_disconnect_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def raise_connection_error(*_args, **_kwargs):
        raise BrokerConnectionError("IB contract qualification timed out")

    monkeypatch.setattr(
        "src.broker_adapters.sim.adapter.SimBrokerAdapter.stream_historical_bars",
        raise_connection_error,
    )

    with TestClient(create_app()) as client:
        response = client.post(
            "/broker/streams/historical-bars",
            json={"contract": {"symbol": "MNQ"}},
        )

    assert response.status_code == 503
    assert response.json()["code"] == "broker_connection_error"


@pytest.mark.asyncio
async def test_client_pnl_request_does_not_forward_account_query_param() -> None:
    client = _RecordingGetBrokerRunnerClient(_FakeResolver())

    await client.get_account_pnl("DU123456", timeout=1.0)

    assert client.gets == [
        ("/broker/account/pnl", {"model_code": None, "timeout": 1.0})
    ]


@pytest.mark.asyncio
async def test_client_start_probes_broker_runner_without_connecting_ib() -> None:
    client = _RecordingGetBrokerRunnerClient(_FakeResolver())

    await client.start()

    assert client.gets == [("/broker/connection", {})]


@pytest.mark.asyncio
async def test_client_runs_registered_resubscribe_tasks_on_connection_restore() -> None:
    client = BrokerRunnerClient(_FakeResolver())
    calls = 0

    async def resubscribe() -> None:
        nonlocal calls
        calls += 1

    client.add_resub_task(resubscribe)
    client._schedule_resubscribe(reason="connection_state:connected")
    task = client._resub_task
    assert task is not None
    await task

    assert calls == 1


def test_sim_historical_bars_are_valid_ohlcv() -> None:
    with TestClient(create_app()) as client:
        bars = client.post(
            "/broker/market/historical-bars",
            json={"contract": {"symbol": "AAPL"}, "duration": "1 D", "bar_size": "1 min"},
        ).json()

    assert len(bars) == 390
    for bar in bars:
        assert bar["low"] <= min(bar["open"], bar["close"])
        assert bar["high"] >= max(bar["open"], bar["close"])
        assert bar["volume"] > 0


def test_sim_historical_bars_respect_requested_recent_window() -> None:
    with TestClient(create_app()) as client:
        bars = client.post(
            "/broker/market/historical-bars",
            json={
                "contract": {"symbol": "MNQ"},
                "end_datetime": "20260701-02:43:52",
                "duration": "1800 S",
                "bar_size": "1 min",
            },
        ).json()

    assert bars
    assert bars[0]["time"] >= "2026-07-01T02:13:52"
    assert bars[-1]["time"] <= "2026-07-01T02:43:52"
    for bar in bars:
        assert bar["low"] <= min(bar["open"], bar["close"])
        assert bar["high"] >= max(bar["open"], bar["close"])
        assert bar["volume"] > 0


def test_sim_future_sessions_are_not_deduplicated_by_calendar_date() -> None:
    with TestClient(create_app()) as client:
        later = client.post(
            "/broker/market/historical-bars",
            json={
                "contract": {"symbol": "MNQ"},
                "end_datetime": "20260702-23:00:00",
                "duration": "1800 S",
                "bar_size": "1 min",
            },
        ).json()
        earlier = client.post(
            "/broker/market/historical-bars",
            json={
                "contract": {"symbol": "MNQ"},
                "end_datetime": "20260701-02:43:52",
                "duration": "1800 S",
                "bar_size": "1 min",
            },
        ).json()

    assert later
    assert earlier
    assert earlier[0]["time"] >= "2026-07-01T02:13:52"
    assert earlier[-1]["time"] <= "2026-07-01T02:43:52"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (IBConnectionError("Lost connection to IB gateway"), "broker_connection_error"),
        (IBMarketDataError("Historical data request timed out"), "broker_market_data_error"),
    ],
)
def test_ib_historical_bar_failures_are_service_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: Exception, code: str
) -> None:
    async def raise_ib_error(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(
        "src.broker_adapters.sim.adapter.SimBrokerAdapter.get_historical_data",
        raise_ib_error,
    )

    with TestClient(create_app()) as client:
        response = client.post(
            "/broker/market/historical-bars",
            json={"contract": {"symbol": "MNQ"}},
        )

    assert response.status_code == 503
    assert response.json() == {"code": code, "message": str(error), "details": {}}


def test_sim_market_order_fills_and_creates_position() -> None:
    with TestClient(create_app()) as client:
        order = client.post(
            "/broker/orders/stock",
            json={"symbol": "AAPL", "side": "BUY", "quantity": 2, "order_type": "MKT"},
        ).json()
        positions = client.get("/broker/account/positions").json()

    assert order["status"] == "Filled"
    assert order["filled"] == 2
    assert any(item["symbol"] == "AAPL" and item["position"] == 2 for item in positions)


@pytest.mark.asyncio
async def test_sim_opening_order_commission_event_does_not_include_order_pnl() -> None:
    adapter = create_adapter({})
    updates = []

    async def record(update):
        updates.append(update)

    adapter.set_trade_update_handler(record)

    await adapter.start()
    await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )

    commission_updates = [
        update
        for update in updates
        if isinstance(update.message, dict)
        and update.message.get("source") == "commissionReportEvent"
    ]
    assert commission_updates
    assert commission_updates[-1].realized_pnl is None
    assert commission_updates[-1].unrealized_pnl is None
    assert "realizedPNL" not in commission_updates[-1].message["commissionReport"]


@pytest.mark.asyncio
async def test_sim_closing_order_commission_event_includes_realized_pnl_only() -> None:
    adapter = create_adapter({})
    updates = []

    async def record(update):
        updates.append(update)

    adapter.set_trade_update_handler(record)

    await adapter.start()
    entry = await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )
    adapter._bars["MNQ"][-1].close = entry.avg_fill_price + 10.0
    await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="SELL", quantity=1, order_type="MKT")
    )

    commission_updates = [
        update
        for update in updates
        if isinstance(update.message, dict)
        and update.message.get("source") == "commissionReportEvent"
    ]
    assert len(commission_updates) == 2
    assert commission_updates[0].realized_pnl is None
    assert commission_updates[-1].realized_pnl is not None
    assert commission_updates[-1].realized_pnl > 0
    assert commission_updates[-1].unrealized_pnl is None
    assert commission_updates[-1].message["commissionReport"]["realizedPNL"] == pytest.approx(
        commission_updates[-1].realized_pnl
    )
