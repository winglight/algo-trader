from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from src.broker_adapters.sim import create_adapter
from src.broker_runner.application import _start_adapter_with_recovery, create_app
from src.broker_runner.settings import BrokerRunnerSettings
from ati_shared_sdk.common.broker.dto import FutureOrderRequest
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerConnectionError, BrokerOrderError
from ati_shared_sdk.common.broker.errors import IBConnectionError, IBMarketDataError, IBOrderError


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


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [BrokerConnectionError("temporarily unavailable"), TimeoutError("upstream timeout")])
async def test_transient_adapter_startup_failure_recovers_with_backoff(
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    class Adapter:
        adapter_id = "ccxt_crypto"

        def __init__(self) -> None:
            self.attempts = 0

        async def start(self) -> None:
            self.attempts += 1
            if self.attempts < 3:
                raise failure

    adapter = Adapter()
    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    await _start_adapter_with_recovery(
        adapter,
        initial_delay=0.01,
        max_delay=0.02,
        sleep=record_sleep,
    )

    assert adapter.attempts == 3
    assert delays == [0.01, 0.02]
    retries = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "broker.adapter.startup_retry"
    ]
    assert len(retries) == 2


def test_broker_runner_sim_capabilities_exclude_dom() -> None:
    with TestClient(create_app()) as client:
        payload = client.get("/broker/capabilities").json()

    assert payload["adapter_name"] == "sim"
    assert "dom" not in payload["market_data_streams"]
    assert "historical_bars" in payload["market_data_streams"]


def test_ibkr_history_routes_never_select_or_connect_a_second_broker() -> None:
    settings = BrokerRunnerSettings(
        adapter_entrypoint="src.broker_adapters.sim:create_adapter",
        profile_registry_enabled=False,
        service_registry_enabled=False,
    )
    with TestClient(create_app(settings)) as client:
        route = "/broker/market/ibkr-research"
        assert client.get(f"{route}/ready").json() == {"connected": None}
        contract = {"symbol": "QQQ", "secType": "STK", "exchange": "SMART", "currency": "USD"}
        assert client.post(f"{route}/contracts", json={"contract": contract}).status_code == 503
        assert client.post(f"{route}/contracts", json={"contract": contract, "host": "other"}).status_code == 422
        response = client.post(f"{route}/bars", json={
            "contract": contract, "end": "2026-12-11T19:00:00Z", "duration": "300 S", "bar_size": "1 min",
        })
        assert response.status_code == 422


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


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        (
            "post",
            "/broker/streams/scanner",
            {
                "ownerId": "screeners:test",
                "request": {
                    "sourceKey": "TOP_PERC_GAIN",
                    "instrument": "STK",
                    "locationCode": "STK.US.MAJOR",
                },
            },
        ),
        ("get", "/broker/news/providers", None),
    ],
)
def test_non_screener_adapter_returns_stable_not_supported(
    method: str,
    path: str,
    payload: dict | None,
) -> None:
    with TestClient(create_app()) as client:
        response = getattr(client, method)(path, json=payload) if payload is not None else getattr(client, method)(path)

    assert response.status_code == 409
    assert response.json()["code"] == "screener_not_supported"


def test_runner_openapi_exposes_screener_stream_and_content_queries() -> None:
    with TestClient(create_app()) as client:
        document = client.get("/openapi.json").json()
        paths = document["paths"]

    assert {
        "/broker/streams/scanner",
        "/broker/streams/{stream_id}/heartbeat",
        "/broker/news/providers",
        "/broker/news/historical",
        "/broker/fundamentals/report",
    } <= set(paths)
    scanner_schema = paths["/broker/streams/scanner"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert scanner_schema["$ref"].endswith("_ScannerStreamBody")
    assert "_ScreenerDiscoveryBody" in document["components"]["schemas"]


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


def test_historical_bar_stream_waits_for_consumer_activation() -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/broker/streams/historical-bars",
            json={
                "contract": {"symbol": "MNQ"},
                "owner_id": "market-data:test",
                "heartbeat_timeout_seconds": 90.0,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["owner_id"] == "market-data:test"
    assert payload["heartbeat_timeout_seconds"] == 90.0
    assert payload["activation_required"] is True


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


def test_realtime_stream_broker_rejection_is_service_unavailable_not_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = IBMarketDataError(
        "No market data during competing live session",
        code="screener_market_data_competing_session",
        details={"nativeCode": 10197, "operation": "realtime_price"},
    )

    async def raise_market_data_error(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(
        "src.broker_adapters.sim.adapter.SimBrokerAdapter.stream_real_time_price",
        raise_market_data_error,
    )

    with TestClient(create_app()) as client:
        response = client.post(
            "/broker/streams/realtime-price",
            json={"contract": {"symbol": "AAPL"}},
        )

    assert response.status_code == 503
    assert response.json() == {
        "code": "screener_market_data_competing_session",
        "message": str(error),
        "details": {"nativeCode": 10197, "operation": "realtime_price"},
    }


@pytest.mark.parametrize("code", ["broker_order_error", "broker_order_outcome_unknown"])
def test_ib_submission_outcome_survives_http_and_shared_client(monkeypatch, code):
    async def submit(*_args, **_kwargs):
        raise IBOrderError("synthetic submission outcome", code=code)

    monkeypatch.setattr("src.broker_adapters.sim.adapter.SimBrokerAdapter.place_stock_order", submit)
    with TestClient(create_app()) as client:
        response = client.post("/broker/orders/stock", json={
            "symbol": "AAPL", "side": "BUY", "quantity": 1, "order_type": "LMT", "limit_price": 10,
        })
    assert response.status_code == 422
    assert response.json()["code"] == code
    with pytest.raises(BrokerOrderError) as failure:
        BrokerRunnerClient._handle_response(response)
    assert failure.value.code == code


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


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["expired", "writer_wait", "prepare", "acknowledge", "ack_timeout"])
async def test_future_submission_deadline_only_stops_work_before_send(monkeypatch, phase):
    import asyncio
    from contextlib import asynccontextmanager
    from time import time

    from algo_trader_broker_sdk import OrderResult
    from algo_trader_broker_sdk.submission_gate import FUTURE_SEND_DEADLINE_PARAM
    from src.broker_runner import application, position_limits

    calls = []
    monkeypatch.setattr(application, "FUTURE_PRE_SEND_SECONDS", 0.1)

    @asynccontextmanager
    async def enter(*_args):
        calls.append("admission")
        if phase == "writer_wait":
            await asyncio.Event().wait()
        yield object()

    async def place(_control, _adapter, request, _target, *, before_native_send):
        calls.append("preparation")
        assert FUTURE_SEND_DEADLINE_PARAM not in request.adapter_parameters
        if phase == "prepare":
            await asyncio.Event().wait()
        before_native_send()
        calls.append("send")
        if phase == "ack_timeout":
            raise TimeoutError("no acknowledgement")
        await asyncio.sleep(0.12)
        return OrderResult("sim", "1", "Submitted", 0, 1, None, {"symbol": "MNQ"})

    monkeypatch.setattr(application, "ordinary_entry", enter)
    monkeypatch.setattr(position_limits, "place_guarded", place)
    app = create_app()
    async with app.router.lifespan_context(app):
        app.state.admission_control = object()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            result = await client.post("/broker/orders/future", json={
                "symbol": "MNQ", "side": "BUY", "quantity": 1, "order_type": "MKT",
                "client_order_id": "deadline-fixture",
                "adapter_parameters": {FUTURE_SEND_DEADLINE_PARAM: time() - 1} if phase == "expired" else {},
            })
    if phase == "acknowledge":
        assert result.status_code == 200, result.text
        assert calls == ["admission", "preparation", "send"]
    elif phase == "ack_timeout":
        assert result.status_code == 400, result.text
        assert result.json()["code"] == "broker_order_outcome_unknown"
        assert calls == ["admission", "preparation", "send"]
    else:
        assert result.status_code == 400, result.text
        assert result.json()["code"] == "future_order_pre_send_timeout"
        assert result.json()["details"]["stage"] == {
            "expired": "runner_checks", "writer_wait": "writer_admission", "prepare": "native_preparation",
        }[phase]
        assert calls == {"expired": [], "writer_wait": ["admission"], "prepare": ["admission", "preparation"]}[phase]


def test_qualification_resumes_only_after_runner_reconnects(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.broker_runner.settings import BrokerRunnerSettings

    adapter = create_adapter({})
    state = SimpleNamespace(connected=False)
    native_qualify = AsyncMock(return_value={'symbol': 'QQQ', 'conId': 123})
    monkeypatch.setattr(adapter, 'connection_state_snapshot', lambda: state)
    monkeypatch.setattr(adapter, 'qualify_contract', native_qualify)
    monkeypatch.setattr('src.broker_runner.application.load_adapter', lambda *_args, **_kwargs: adapter)
    settings = BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False, redis_url=None)
    with TestClient(create_app(settings)) as client:
        response = client.post('/broker/contracts/qualify', json={'symbol': 'QQQ'})
        assert response.status_code == 503
        assert response.json()['details']['recovery_managed_by_runner'] is True
        native_qualify.assert_not_awaited()
        state.connected = True
        response = client.post('/broker/contracts/qualify', json={'symbol': 'QQQ'})
        assert response.status_code == 200 and response.json()['conId'] == 123
        native_qualify.assert_awaited_once()
