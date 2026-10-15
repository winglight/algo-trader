from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from algo_trader_broker_sdk import BrokerHistoricalNewsRequest, ScreenerDiscoveryRequest
from algo_trader_broker_adapter_ibkr_paper.client import IBAsyncClient, _build_scanner_subscription
from algo_trader_broker_adapter_ibkr_paper.exceptions import IBScreenerError


class _Event:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, handler: Any):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler: Any):
        self.handlers.remove(handler)
        return self

    def emit(self, *args: Any) -> None:
        for handler in list(self.handlers):
            handler(*args)


class _ScanData(list[Any]):
    def __init__(self) -> None:
        super().__init__()
        self.reqId = 41
        self.updateEvent = _Event()


class _IB:
    def __init__(self) -> None:
        self.errorEvent = _Event()
        self.scan_data = _ScanData()
        self.cancel_count = 0
        self.subscription: Any = None
        self.filters: list[Any] = []

    def reqScannerSubscription(
        self,
        subscription: Any,
        scannerSubscriptionOptions: list[Any] | None = None,
        scannerSubscriptionFilterOptions: list[Any] | None = None,
    ) -> _ScanData:
        self.subscription = subscription
        self.filters = list(scannerSubscriptionFilterOptions or [])
        return self.scan_data

    def cancelScannerSubscription(self, scan_data: _ScanData) -> None:
        assert scan_data is self.scan_data
        self.cancel_count += 1

    async def reqNewsProvidersAsync(self) -> list[Any]:
        return [SimpleNamespace(code="DJNL", name="Dow Jones Newsletters")]

    async def reqHistoricalNewsAsync(self, *_args: Any) -> list[Any]:
        return [
            SimpleNamespace(
                articleId="article-1",
                providerCode="DJNL",
                time="2026-08-11 09:30:00",
                headline="Metadata headline",
            )
        ]

    async def reqFundamentalDataAsync(self, *_args: Any) -> str:
        error = RuntimeError("Fundamentals data is not allowed")
        error.errorCode = 10358  # type: ignore[attr-defined]
        raise error


class _CompetingSessionIB(_IB):
    async def reqTickersAsync(self, _contract: Any) -> list[Any]:
        self.errorEvent.emit(-1, 10197, "No market data during competing live session", None)
        return []

    def reqMktData(self, *_args: Any) -> Any:
        return SimpleNamespace(reqId=99)


def _entry(rank: int, symbol: str, con_id: int) -> Any:
    contract = SimpleNamespace(
        symbol=symbol,
        localSymbol=symbol,
        exchange="SMART",
        primaryExchange="NASDAQ",
        currency="USD",
        secType="STK",
        conId=con_id,
        tradingClass="NMS",
    )
    return SimpleNamespace(rank=rank, contractDetails=SimpleNamespace(contract=contract))


def _request() -> ScreenerDiscoveryRequest:
    return ScreenerDiscoveryRequest(
        source_key="TOP_PERC_GAIN",
        instrument="STK",
        location_code="STK.US.MAJOR",
        max_rows=50,
        parameters={"priceAbove": 2, "priceBelow": 20},
    )


def _client(monkeypatch: pytest.MonkeyPatch, ib: _IB) -> IBAsyncClient:
    client = object.__new__(IBAsyncClient)

    async def ensure_connected() -> _IB:
        return ib

    monkeypatch.setattr(client, "ensure_connected", ensure_connected)
    return client


@pytest.mark.asyncio
async def test_scanner_stream_emits_complete_snapshot_and_cancels_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = _IB()
    client = _client(monkeypatch, ib)
    iterator = client.stream_scanner_data(_request())
    pending = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0)

    ib.scan_data.extend([_entry(0, "AAPL", 1), _entry(1, "TSLA", 2)])
    ib.scan_data.updateEvent.emit(ib.scan_data)
    snapshot = await pending

    assert snapshot.source_key == "TOP_PERC_GAIN"
    assert snapshot.replace is True
    assert snapshot.native_request_id == 41
    assert [(row.rank, row.symbol, row.contract_id) for row in snapshot.rows] == [
        (0, "AAPL", 1),
        (1, "TSLA", 2),
    ]
    assert len(ib.scan_data.updateEvent.handlers) == 1
    await iterator.aclose()
    await iterator.aclose()
    assert ib.cancel_count == 1
    assert ib.scan_data.updateEvent.handlers == []
    assert ib.errorEvent.handlers == []


@pytest.mark.asyncio
async def test_scanner_stream_queue_is_latest_only(monkeypatch: pytest.MonkeyPatch) -> None:
    ib = _IB()
    client = _client(monkeypatch, ib)
    iterator = client.stream_scanner_data(_request())
    first = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0)
    ib.scan_data[:] = [_entry(0, "OLD", 1)]
    ib.scan_data.updateEvent.emit(ib.scan_data)
    ib.scan_data[:] = [_entry(0, "NEW", 2)]
    ib.scan_data.updateEvent.emit(ib.scan_data)
    await asyncio.sleep(0)

    snapshot = await first
    assert [row.symbol for row in snapshot.rows] == ["NEW"]
    await iterator.aclose()


@pytest.mark.asyncio
async def test_scanner_stream_cancellation_does_not_leak_queue_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = _IB()
    client = _client(monkeypatch, ib)
    iterator = client.stream_scanner_data(_request())
    pending = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0)

    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await iterator.aclose()
    await asyncio.sleep(0)

    current = asyncio.current_task()
    leaked_queue_tasks = [
        task
        for task in asyncio.all_tasks()
        if task is not current
        and not task.done()
        and "Queue.get" in getattr(task.get_coro(), "__qualname__", "")
    ]
    assert leaked_queue_tasks == []
    assert ib.cancel_count == 1


@pytest.mark.asyncio
async def test_scanner_native_errors_use_stable_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    ib = _IB()
    client = _client(monkeypatch, ib)
    iterator = client.stream_scanner_data(_request())
    pending = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0)
    ib.errorEvent.emit(41, 322, "Only 10 simultaneous API scanner subscriptions are allowed", None)

    with pytest.raises(IBScreenerError) as error:
        await pending
    assert error.value.code == "screener_scanner_subscription_limit"
    assert error.value.details["nativeCode"] == 322
    assert ib.cancel_count == 1


@pytest.mark.asyncio
async def test_scanner_ignores_ib_farm_connectivity_notices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = _IB()
    client = _client(monkeypatch, ib)
    iterator = client.stream_scanner_data(_request())
    pending = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0)
    ib.errorEvent.emit(-1, 2104, "Market data farm connection is OK:usfarm", None)
    ib.errorEvent.emit(-1, 2106, "HMDS data farm connection is OK:ushmds", None)
    ib.scan_data[:] = [_entry(0, "AAPL", 1)]
    ib.scan_data.updateEvent.emit(ib.scan_data)

    snapshot = await pending
    await iterator.aclose()

    assert snapshot.rows[0].symbol == "AAPL"
    assert ib.cancel_count == 1


@pytest.mark.asyncio
async def test_scanner_native_no_items_notice_returns_empty_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = _IB()
    client = _client(monkeypatch, ib)
    iterator = client.stream_scanner_data(_request())
    pending = asyncio.create_task(anext(iterator))
    await asyncio.sleep(0)
    ib.errorEvent.emit(
        41,
        165,
        "Historical Market Data Service query message:no items retrieved",
        None,
    )

    snapshot = await pending
    await iterator.aclose()

    assert snapshot.rows == ()
    assert ib.cancel_count == 1


def test_scanner_subscription_rejects_unknown_native_fields() -> None:
    with pytest.raises(IBScreenerError) as error:
        _build_scanner_subscription(
            {
                "scanCode": "TOP_PERC_GAIN",
                "instrument": "STK",
                "locationCode": "STK.US.MAJOR",
                "unknownField": "unsafe",
            }
        )
    assert error.value.code == "screener_scanner_parameter_invalid"


@pytest.mark.parametrize(
    "payload",
    [
        {
            "scanCode": "TOP_PERC_GAIN",
            "instrument": "STK",
            "locationCode": "STK.US.MAJOR",
            "numberOfRows": 51,
        },
        {
            "scanCode": ["TOP_PERC_GAIN"],
            "instrument": "STK",
            "locationCode": "STK.US.MAJOR",
        },
        {
            "scanCode": "TOP_PERC_GAIN",
            "instrument": "STK",
            "locationCode": "STK.US.MAJOR",
            "filters": [{"tag": "priceAbove", "value": {"unsafe": 2}}],
        },
    ],
)
def test_scanner_subscription_rejects_invalid_types_and_limits(payload: dict[str, Any]) -> None:
    with pytest.raises(IBScreenerError) as error:
        _build_scanner_subscription(payload)
    assert error.value.code == "screener_scanner_parameter_invalid"


@pytest.mark.asyncio
async def test_news_metadata_is_normalized_without_article_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = _IB()
    client = _client(monkeypatch, ib)
    now = datetime.now(UTC)

    providers = await client.request_news_providers()
    items = await client.request_historical_news(
        BrokerHistoricalNewsRequest(
            contract_id=123,
            provider_codes=("DJNL",),
            start_at=now - timedelta(days=7),
            end_at=now,
        )
    )

    assert [(item.code, item.name) for item in providers] == [
        ("DJNL", "Dow Jones Newsletters")
    ]
    assert items[0].article_id == "article-1"
    assert items[0].provider_code == "DJNL"
    assert not hasattr(items[0], "article_body")


@pytest.mark.asyncio
async def test_fundamental_permission_error_is_projected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, _IB())

    with pytest.raises(IBScreenerError) as error:
        await client.request_fundamental_report(object(), report_type="ReportSnapshot")
    assert error.value.code == "screener_fundamental_permission_denied"
    assert error.value.details["nativeCode"] == 10358


@pytest.mark.asyncio
async def test_nonstock_market_snapshot_competing_session_is_not_masked_as_null_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = _CompetingSessionIB()
    client = _client(monkeypatch, ib)
    client._settings = SimpleNamespace(historical_timeout=0.1)  # noqa: SLF001

    async def run_with_ib(func: Any) -> Any:
        return await func(ib)

    monkeypatch.setattr(client, "_run_with_ib_async", run_with_ib)
    contract = SimpleNamespace(conId=1, symbol="AAPL", secType="IND")

    with pytest.raises(IBScreenerError) as error:
        await client.request_market_snapshot(contract)
    assert error.value.code == "screener_market_data_competing_session"
    assert error.value.details["nativeCode"] == 10197
