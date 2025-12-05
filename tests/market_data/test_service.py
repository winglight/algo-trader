from __future__ import annotations

import asyncio
import logging
import math
from datetime import date, datetime, timedelta, timezone
from itertools import count

from types import SimpleNamespace
from typing import Any, Iterable, Mapping

import pytest

from ib_async import Contract, Future, Stock

import src.ib.contract_builder as ib_contract_builder

from src.market_data import (
    MarketDataService,
    MarketDataServiceError,
    MarketDataSubscription,
    RealTimeDataUnavailableError,
)
from src.market_data.service import (
    _SubscriptionHandle,
    _build_contract_qualification_candidates,
    _infer_future_expiry,
    _normalise_index_future_exchange,
    _format_ib_timestamp,
    _is_bar_stream_reset_error,
    _is_dom_qualification_error,
    _is_dom_reset_error,
    _bar_to_dict,
    _parse_duration,
    _timeframe_interval,
    SubscriptionFeatureState,
    SubscriptionNotFoundError,
)
from src.ib.client import _build_realtime_price
from src.ib.exceptions import IBMarketDataError
from src.ib.market_data import DOMLevel, DOMSnapshot, HistoricalBar, RealTimePrice
from src.redis_client.serialization import serialize_message


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class RecordingPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, message: dict[str, Any]) -> int:
        self.messages.append((channel, message))
        return 1


class ExplodingPersistenceWorker:
    """Persistence stub that raises when enqueueing records."""

    def __init__(self) -> None:
        self.started = False
        self.shutdown_called = False
        self.bar_calls = 0
        self.dom_calls = 0
        self.metrics_calls = 0

    async def start(self) -> None:
        self.started = True

    async def shutdown(self) -> None:
        self.shutdown_called = True

    async def enqueue_bars(
        self,
        subscription: MarketDataSubscription,
        bars: Iterable[Mapping[str, Any]],
        *,
        timeframe: str,
    ) -> None:
        self.bar_calls += 1
        raise RuntimeError("bar persistence unavailable")

    async def enqueue_dom(
        self, subscription: MarketDataSubscription, payload: Mapping[str, Any]
    ) -> None:
        self.dom_calls += 1
        raise RuntimeError("dom persistence unavailable")

    async def enqueue_dom_metrics(
        self, subscription: MarketDataSubscription, metrics: Mapping[str, Any]
    ) -> None:
        self.metrics_calls += 1
        raise RuntimeError("dom metrics persistence unavailable")


_STOP = object()


class FakeIBClient:
    def __init__(self) -> None:
        self.connected = False
        self.depth_streams: dict[object, asyncio.Queue] = {}
        self.price_streams: dict[object, asyncio.Queue] = {}
        self.bar_streams: dict[object, asyncio.Queue] = {}
        self.depth_ready: dict[object, asyncio.Event] = {}
        self.price_ready: dict[object, asyncio.Event] = {}
        self.bar_ready: dict[object, asyncio.Event] = {}
        self.historical_data: dict[object, list[HistoricalBar]] = {}
        self.stream_market_depth_calls: list[tuple[object, int | None]] = []
        self.stream_real_time_price_calls: list[tuple[object, bool]] = []
        self.stream_historical_bars_calls: list[tuple[object, str, str, str, bool, bool]] = []
        self.get_historical_data_calls: list[
            tuple[object, str, str, str, str, bool]
        ] = []

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def stream_market_depth(self, contract: object, *, depth: int | None = None):
        self.stream_market_depth_calls.append((contract, depth))
        queue = self.depth_streams.setdefault(contract, asyncio.Queue())
        self.depth_ready.setdefault(contract, asyncio.Event()).set()
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            yield item

    async def stream_real_time_price(self, contract: object, *, snapshot: bool = False):
        self.stream_real_time_price_calls.append((contract, snapshot))
        queue = self.price_streams.setdefault(contract, asyncio.Queue())
        self.price_ready.setdefault(contract, asyncio.Event()).set()
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            yield item

    async def stream_historical_bars(
        self,
        contract: object,
        *,
        end_datetime: str | None = None,
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
        keep_up_to_date: bool = True,
        emit_history: bool = False,
    ):
        end_value = end_datetime or ""
        self.stream_historical_bars_calls.append(
            (
                contract,
                end_value,
                duration,
                bar_size,
                what_to_show,
                use_rth,
            )
        )
        queue = self.bar_streams.setdefault(contract, asyncio.Queue())
        self.bar_ready.setdefault(contract, asyncio.Event()).set()
        if emit_history:
            for bar in self.historical_data.get(contract, []):
                await queue.put(bar)
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            yield item

    async def get_historical_data(
        self,
        contract: object,
        *,
        end_datetime: str | None = None,
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> list[HistoricalBar]:
        end_value = end_datetime or ""
        self.get_historical_data_calls.append(
            (contract, end_value, duration, bar_size, what_to_show, use_rth)
        )
        return list(self.historical_data.get(contract, []))

    async def push_depth(self, contract: object, snapshot: DOMSnapshot) -> None:
        await self.depth_streams[contract].put(snapshot)

    async def push_price(self, contract: object, tick: RealTimePrice) -> None:
        await self.price_streams[contract].put(tick)

    async def push_bar(self, contract: object, bar: HistoricalBar) -> None:
        await self.bar_streams[contract].put(bar)

    async def wait_for_depth(self, contract: object) -> None:
        event = self.depth_ready.setdefault(contract, asyncio.Event())
        await event.wait()

    async def wait_for_price(self, contract: object) -> None:
        event = self.price_ready.setdefault(contract, asyncio.Event())
        await event.wait()

    async def wait_for_bars(self, contract: object) -> None:
        event = self.bar_ready.setdefault(contract, asyncio.Event())
        await event.wait()

    async def stop_depth(self, contract: object) -> None:
        await self.depth_streams[contract].put(_STOP)

    async def stop_price(self, contract: object) -> None:
        await self.price_streams[contract].put(_STOP)

    async def stop_bars(self, contract: object) -> None:
        await self.bar_streams[contract].put(_STOP)


_CONTRACT_IDS = count(1000)


def make_future_contract(symbol: str, exchange: str, *, currency: str = "USD") -> Future:
    contract = Future(
        symbol=symbol,
        lastTradeDateOrContractMonth="202406",
        exchange=exchange,
        currency=currency,
    )
    contract.conId = next(_CONTRACT_IDS)
    return contract


def make_stock_contract(symbol: str, exchange: str, *, currency: str = "USD") -> Stock:
    contract = Stock(symbol=symbol, exchange=exchange, currency=currency)
    contract.conId = next(_CONTRACT_IDS)
    return contract


def make_base_contract(symbol: str, sec_type: str, *, exchange: str = "", currency: str = "USD") -> Contract:
    contract = Contract(symbol=symbol, secType=sec_type, exchange=exchange, currency=currency)
    contract.conId = next(_CONTRACT_IDS)
    return contract


def test_subscription_feature_state_tracks_multi_source_references() -> None:
    state = SubscriptionFeatureState()
    ticker_config = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_ticker=True,
        enable_bars=False,
        metadata={"source": "alpha"},
    )
    bars_config = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        metadata={"source": "beta"},
    )

    state.add_reference("owner", ticker_config)
    state.add_reference("owner", bars_config)

    assert state.reference_count == 2
    assert state.ticker == 1
    assert state.bars == 1
    assert state.dom == 0
    metadata_sources = {item.get("source") for item in state.metadata_items()}
    assert metadata_sources == {"alpha", "beta"}

    disabled = state.disable_streams(["ticker"], source="alpha")
    assert disabled is True
    assert state.ticker == 0
    assert state.bars == 1
    assert state.reference_count == 1
    remaining_metadata = list(state.metadata_items())
    assert remaining_metadata == [{"source": "beta"}]

    removed = state.remove_reference(source="beta")
    assert removed is not None
    assert state.is_empty
    assert state.reference_count == 0


class UnsupportedDepthIBClient:
    def __init__(self, error_message: str | None = None) -> None:
        self.connected = False
        self.stream_market_depth_calls: list[tuple[object, int | None]] = []
        self._error_message = (
            error_message
            or "Error 10092: deep market data is not supported"
        )

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def stream_market_depth(self, contract: object, *, depth: int | None = None):
        self.stream_market_depth_calls.append((contract, depth))
        cause = RuntimeError(self._error_message)
        raise IBMarketDataError("Failed to subscribe to market depth") from cause
        if False:  # pragma: no cover - satisfy async generator constraints
            yield None


def test_subscription_resolved_bar_size_uses_metadata_timeframe(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_BAR_SIZE": "1 min"}
    )
    subscription = MarketDataSubscription(
        symbol="ES",
        enable_bars=True,
        metadata={"timeframe": "5m"},
    )

    assert subscription.resolved_bar_timeframe(settings) == "bar_5m"
    assert subscription.resolved_bar_size(settings) == "5 mins"


def test_subscription_resolved_bar_size_uses_bar_timeframe_field(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_BAR_SIZE": "1 min"}
    )
    subscription = MarketDataSubscription(
        symbol="ES",
        enable_bars=True,
        bar_timeframe="bar_1h",
    )

    assert subscription.resolved_bar_timeframe(settings) == "bar_1h"
    assert subscription.resolved_bar_size(settings) == "1 hour"


def test_subscription_resolved_bar_size_falls_back_to_default_on_invalid_timeframe(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_BAR_SIZE": "2 mins"}
    )
    subscription = MarketDataSubscription(
        symbol="ES",
        enable_bars=True,
        metadata={"timeframe": "invalid"},
    )

    assert subscription.resolved_bar_timeframe(settings) == "bar_1s"
    assert subscription.resolved_bar_size(settings) == settings.default_bar_size


class StubHistoricalProvider:
    def __init__(self, bars: list[dict[str, Any]]) -> None:
        self.bars = bars
        self.fetch_calls: list[tuple[str, str]] = []

    async def fetch_bars(
        self,
        symbol: str,
        timeframe: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        self.fetch_calls.append((symbol, timeframe))
        return list(self.bars)

def test_default_contract_factory_routes_futures_through_primary_exchange(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="SMART",
        currency="USD",
    )

    contract = service._default_contract_factory(config)

    assert contract.exchange == "CME"
    # When we normalise futures away from SMART we should not force an invalid
    # primary exchange; leave it unset so IB can determine the venue.
    assert contract.primaryExchange in {"", None, "SMART"}


def test_default_contract_factory_respects_existing_primary_exchange(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="SMART",
        currency="USD",
        metadata={"primary_exchange": "CME"},
    )

    contract = service._default_contract_factory(config)

    assert contract.exchange == "CME"
    # metadata should win so we keep CME instead of overriding with SMART
    assert contract.primaryExchange == "CME"


def test_default_contract_factory_ignores_root_local_symbol_for_futures(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        local_symbol="mnq",  # user provided root symbol instead of month code
    )

    contract = service._default_contract_factory(config)

    assert getattr(contract, "localSymbol", "") in {"", None}


def test_default_contract_factory_infers_future_expiry(
    market_data_service_settings_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)

    inferred_expiry = "20251219"
    calls: dict[str, Any] = {}

    def fake_infer(
        symbol: str,
        metadata: dict[str, Any],
        *,
        local_symbol: str | None = None,
        today: date | None = None,
    ) -> str:
        calls["symbol"] = symbol
        calls["local_symbol"] = local_symbol
        calls["metadata"] = metadata
        return inferred_expiry

    monkeypatch.setattr("src.ib.contract_builder._infer_future_expiry", fake_infer)

    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
    )

    contract = service._default_contract_factory(config)

    assert contract.lastTradeDateOrContractMonth == inferred_expiry
    assert calls["symbol"] == "MNQ"
    assert calls["local_symbol"] is None
    assert calls["metadata"] == {}


def test_default_contract_factory_promotes_index_future_symbol(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MNQ",
        exchange="SMART",
        currency=None,
    )

    contract = service._default_contract_factory(config)

    assert isinstance(contract, Future)
    assert config.sec_type == "FUT"
    assert contract.exchange == "CME"
    assert config.exchange == "CME"
    assert config.currency == "USD"
    assert contract.lastTradeDateOrContractMonth


@pytest.mark.parametrize(
    ("symbol", "exchange", "expected"),
    (
        ("M2K", "NYBOT", "CME"),
        ("M2KZ4", "NYBOT", "CME"),
        ("RTY", "NYBOT", "CME"),
        ("ES", "CME", "CME"),
        ("MNQ", "", "CME"),
        ("YM", "CBOT", "CBOT"),
    ),
)
def test_normalise_index_future_exchange(symbol: str, exchange: str, expected: str) -> None:
    assert _normalise_index_future_exchange(symbol, exchange) == expected


@pytest.mark.parametrize(
    "exchange",
    ("CME", "CBOE"),
)
def test_build_contract_qualification_candidates_includes_cfe_for_vix(
    exchange: str,
) -> None:
    contract = Future(
        symbol="VX",
        lastTradeDateOrContractMonth="202406",
        exchange=exchange,
        currency="USD",
    )

    candidates = _build_contract_qualification_candidates(contract)

    exchanges = {getattr(candidate, "exchange", None) for candidate in candidates}
    assert "CFE" in exchanges
    assert any(
        (getattr(candidate, "primaryExchange", None) or "")
        == (getattr(contract, "primaryExchange", None) or "")
        for candidate in candidates
        if getattr(candidate, "exchange", None) == "CFE"
    )


def test_build_contract_qualification_candidates_includes_cme_for_met() -> None:
    contract = Future(
        symbol="MET",
        lastTradeDateOrContractMonth="202405",
        exchange="CME",
        currency="USD",
    )

    candidates = _build_contract_qualification_candidates(contract)

    exchanges = {getattr(candidate, "exchange", None) for candidate in candidates}
    assert "CME" in exchanges


def test_build_contract_qualification_candidates_index_future_primary_alignment() -> None:
    contract = Future(
        symbol="MNQ",
        lastTradeDateOrContractMonth="202406",
        exchange="CME",
        currency="USD",
    )

    candidates = _build_contract_qualification_candidates(contract)

    globex_candidates = [
        candidate
        for candidate in candidates
        if getattr(candidate, "exchange", None) == "GLOBEX"
    ]

    assert globex_candidates, "Expected a GLOBEX variant to be generated"
    assert all(
        (
            getattr(candidate, "primaryExchange", None) is None
            or getattr(candidate, "primaryExchange", None)
            == getattr(candidate, "exchange", None)
        )
        for candidate in globex_candidates
    ), "Primary exchange should not contradict the exchange for index futures"


@pytest.mark.anyio
async def test_resolve_contract_retries_with_relaxed_future_contract(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MES",
        exchange=None,
        metadata={"multiplier": "5"},
        enable_dom=False,
        enable_ticker=False,
        enable_bars=False,
    )

    qualified_contract = Future(
        symbol="MES",
        lastTradeDateOrContractMonth="202512",
        exchange="CME",
        currency="USD",
    )
    qualified_contract.conId = 123456

    attempts: list[dict[str, Any]] = []

    class DummyIBClient:
        async def qualify_contract(self, candidate: Any) -> Any:
            attempts.append(
                {
                    "exchange": getattr(candidate, "exchange", None),
                    "expiry": getattr(candidate, "lastTradeDateOrContractMonth", None),
                    "localSymbol": getattr(candidate, "localSymbol", None),
                    "tradingClass": getattr(candidate, "tradingClass", None),
                }
            )
            if len(attempts) < 3:
                return None
            return [qualified_contract]

    service._ib_client = DummyIBClient()  # type: ignore[assignment]

    contract = await service._resolve_contract(config)

    assert contract is qualified_contract
    assert config.contract is qualified_contract
    assert contract.conId == 123456
    assert attempts[0]["expiry"] == "20251219"
    assert attempts[0]["exchange"] == "CME"
    assert any((item["exchange"] or "").upper() == "GLOBEX" for item in attempts)
    assert any(item["expiry"] == "202512" for item in attempts)
    assert any((item["exchange"] or "").upper() == "CME" for item in attempts)


@pytest.mark.anyio
async def test_resolve_contract_raises_when_ib_returns_no_candidates(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MES",
        exchange="SMART",
        metadata={"multiplier": "5"},
        enable_dom=False,
        enable_ticker=False,
        enable_bars=False,
    )

    class DummyIBClient:
        async def qualify_contract(self, _contract: Any) -> Any:
            return None

    service._ib_client = DummyIBClient()  # type: ignore[assignment]

    with pytest.raises(MarketDataServiceError):
        await service._resolve_contract(config)


def test_infer_future_expiry_uses_quarterly_schedule() -> None:
    metadata: dict[str, Any] = {}
    expiry = _infer_future_expiry("MNQ", metadata, today=date(2024, 5, 1))
    assert expiry == "20240621"


def test_infer_future_expiry_respects_offset() -> None:
    metadata: dict[str, Any] = {"expiry_offset": 1}
    expiry = _infer_future_expiry("MNQ", metadata, today=date(2024, 5, 1))
    assert expiry == "20240920"


def test_infer_future_expiry_from_local_symbol() -> None:
    metadata: dict[str, Any] = {}
    expiry = _infer_future_expiry(
        "MNQ",
        metadata,
        local_symbol="MNQZ5",
        today=date(2024, 5, 1),
    )
    assert expiry == "20251219"


@pytest.mark.anyio
async def test_resolve_contract_infers_vix_future_expiry(
    market_data_service_settings_factory, monkeypatch
) -> None:
    class FixedDate(date):
        @classmethod
        def today(cls) -> date:  # type: ignore[override]
            return date(2024, 3, 10)

    monkeypatch.setattr(ib_contract_builder, "date", FixedDate)

    expected_expiry = ib_contract_builder._nearest_vix_expiry(
        today=FixedDate.today()
    )

    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CFE"}
    )
    service = MarketDataService(settings)

    subscription = MarketDataSubscription(
        symbol="VX",
        sec_type="FUT",
        exchange="CFE",
        enable_dom=False,
        enable_ticker=False,
    )

    qualified = Future(
        symbol="VX",
        lastTradeDateOrContractMonth=expected_expiry,
        exchange="CFE",
        currency="USD",
    )
    qualified.conId = 654321

    class DummyIBClient:
        def __init__(self) -> None:
            self.calls: list[Future] = []

        async def qualify_contract(self, candidate: Any) -> Any:
            self.calls.append(candidate)
            return [qualified]

    client = DummyIBClient()
    service._ib_client = client  # type: ignore[assignment]

    contract = await service._resolve_contract(subscription)

    assert contract is qualified
    assert subscription.contract is qualified
    assert contract.conId == 654321
    assert client.calls
    inferred = client.calls[0]
    assert getattr(inferred, "lastTradeDateOrContractMonth", None) == expected_expiry

    await service.shutdown()


@pytest.mark.anyio
async def test_upsert_subscription_infers_future_identifier(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    subscription = MarketDataSubscription(
        symbol="MNQ",
        exchange="SMART",
        enable_dom=False,
        enable_ticker=False,
    )

    result = await service.upsert_subscription(subscription)
    sub_id = result.subscription_id

    assert sub_id == "MNQ"
    assert subscription.sec_type == "FUT"
    assert subscription.exchange == "CME"
    assert subscription.currency == "USD"
    assert isinstance(subscription.contract, Future)

    assert subscription.contract is not None

    await service.shutdown()


@pytest.mark.anyio
async def test_upsert_subscription_preserves_future_sec_type_on_reupsert(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    initial = MarketDataSubscription(
        symbol="MNQ",
        exchange="SMART",
        enable_dom=False,
        enable_ticker=False,
    )

    first_result = await service.upsert_subscription(initial)
    assert first_result.subscription_id == "MNQ"
    assert initial.sec_type == "FUT"

    updated = MarketDataSubscription(
        symbol="MNQ",
        exchange="SMART",
        enable_dom=False,
        enable_ticker=False,
    )

    second_result = await service.upsert_subscription(updated)
    assert second_result.subscription_id == "MNQ"
    assert updated.sec_type == "FUT"

    active_configs = await service.list_active()
    assert [snapshot.config.sec_type for snapshot in active_configs] == ["FUT"]

    await service.shutdown()


@pytest.mark.anyio
async def test_upsert_subscription_preserves_dom_for_multi_owner_downgrade(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    es_contract = make_future_contract("ES", "CME")
    dom_subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=es_contract,
        enable_dom=True,
        enable_ticker=False,
        enable_bars=False,
    )

    first_result = await service.upsert_subscription(
        dom_subscription, owner_id="alpha"
    )
    assert first_result.subscription_id == dom_subscription.subscription_id

    handle = service._subscriptions[first_result.subscription_id]
    assert handle.config.enable_dom is True
    dom_task = handle.dom_task
    assert dom_task is not None

    bars_only = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=es_contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
    )

    second_result = await service.upsert_subscription(
        bars_only, owner_id="beta"
    )
    assert second_result.subscription_id == dom_subscription.subscription_id

    current_handle = service._subscriptions[dom_subscription.subscription_id]
    assert current_handle is handle
    assert current_handle.dom_task is dom_task

    await asyncio.wait_for(fake_ib.wait_for_bars(es_contract), timeout=1)
    await asyncio.sleep(0.05)

    assert not dom_task.cancelled()
    assert handle.config.enable_dom is True
    assert handle.config.enable_bars is True
    assert bars_only.enable_dom is True
    assert bars_only.enable_bars is True
    assert handle.bar_task is not None
    assert len(fake_ib.stream_market_depth_calls) == 1

    await service.shutdown()


@pytest.mark.anyio
async def test_remove_subscription_downgrades_streams_per_owner(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    es_contract = make_future_contract("ES", "CME")
    dom_subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=es_contract,
        enable_dom=True,
        enable_ticker=False,
        enable_bars=False,
        metadata={"owner": "alpha"},
    )

    await service.upsert_subscription(dom_subscription, owner_id="alpha")

    bars_subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=es_contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        metadata={"owner": "beta"},
    )

    await service.upsert_subscription(bars_subscription, owner_id="beta")

    handle = service._subscriptions[dom_subscription.subscription_id]
    await fake_ib.wait_for_depth(es_contract)
    await fake_ib.wait_for_bars(es_contract)

    assert handle.dom_task is not None
    assert handle.bar_task is not None

    await service.remove_subscription(dom_subscription.subscription_id, owner_id="beta")

    assert handle.dom_task is not None and not handle.dom_task.cancelled()
    assert handle.bar_task is None
    assert handle.config.enable_dom is True
    assert handle.config.enable_bars is False

    owner_states = service._subscription_owners[dom_subscription.subscription_id]
    assert set(owner_states) == {"alpha"}
    alpha_state = owner_states["alpha"]
    assert alpha_state.dom == 1
    assert alpha_state.bars == 0
    assert alpha_state.ticker == 0

    await service.remove_subscription(dom_subscription.subscription_id, owner_id="alpha")

    assert dom_subscription.subscription_id not in service._subscriptions
    assert dom_subscription.subscription_id in service._passive_configs

    await service.shutdown()


@pytest.mark.anyio
async def test_subscription_metadata_tracks_distinct_owners(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    aapl_contract = make_stock_contract("AAPL", "NASDAQ")

    alpha_subscription = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract=aapl_contract,
        enable_dom=False,
        enable_ticker=True,
        metadata={"alpha": True},
    )

    await service.upsert_subscription(alpha_subscription, owner_id="alpha")

    beta_subscription = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract=aapl_contract,
        enable_dom=False,
        enable_ticker=True,
        metadata={"beta": True},
    )

    await service.upsert_subscription(beta_subscription, owner_id="beta")

    handle = service._subscriptions[alpha_subscription.subscription_id]
    metadata = handle.config.metadata or {}
    assert isinstance(metadata, Mapping)
    ticker_metadata = metadata.get("ticker") if isinstance(metadata, Mapping) else None
    assert isinstance(ticker_metadata, Mapping)
    subscribers = ticker_metadata.get("subscribers") if isinstance(ticker_metadata, Mapping) else None
    assert isinstance(subscribers, list) and len(subscribers) == 2
    subscriber_sources = {item.get("metadata", {}).get("source") for item in subscribers}
    assert subscriber_sources == {"alpha", "beta"}

    await service.remove_subscription(alpha_subscription.subscription_id, owner_id="beta")

    remaining_metadata = handle.config.metadata or {}
    assert isinstance(remaining_metadata, Mapping)
    ticker_after = remaining_metadata.get("ticker") if isinstance(remaining_metadata, Mapping) else None
    assert isinstance(ticker_after, Mapping)
    subscribers_after = ticker_after.get("subscribers") if isinstance(ticker_after, Mapping) else None
    assert isinstance(subscribers_after, list) and len(subscribers_after) == 1
    subscriber_metadata = subscribers_after[0].get("metadata", {})
    assert subscriber_metadata.get("source") == "alpha"

    await service.shutdown()


@pytest.mark.anyio
async def test_remove_subscription_respects_source_selector(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    contract = make_stock_contract("AAPL", "NASDAQ")

    alpha_config = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract=contract,
        enable_dom=False,
        enable_ticker=True,
        metadata={"source": "alpha"},
    )

    beta_config = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract=contract,
        enable_dom=False,
        enable_ticker=True,
        metadata={"strategy_id": "beta"},
    )

    await service.upsert_subscription(alpha_config, owner_id="owner")
    await service.upsert_subscription(beta_config, owner_id="owner")

    snapshots = await service.list_active()
    assert len(snapshots) == 1
    snapshot_streams = snapshots[0].streams
    ticker_stream = snapshot_streams.get("ticker", {})
    subscribers = ticker_stream.get("subscribers", []) if isinstance(ticker_stream, Mapping) else []
    assert len(subscribers) == 1
    subscriber_entry = subscribers[0]
    attachments = subscriber_entry.get("attachments", []) if isinstance(subscriber_entry, Mapping) else []
    assert [attachment.get("source") for attachment in attachments] == ["alpha", "beta"]

    owner_state = service._subscription_owners[alpha_config.subscription_id]["owner"]
    assert owner_state.reference_count == 2
    assert [attachment.source for attachment in owner_state._references] == [
        "alpha",
        "beta",
    ]

    await service.remove_subscription(
        alpha_config.subscription_id,
        owner_id="owner",
        streams=("ticker",),
        source="alpha",
    )

    owner_state_after = service._subscription_owners[alpha_config.subscription_id]["owner"]
    assert owner_state_after.reference_count == 1
    assert [attachment.source for attachment in owner_state_after._references] == [
        "beta"
    ]
    snapshots_after = await service.list_active()
    ticker_stream_after = snapshots_after[0].streams.get("ticker", {})
    subscribers_after = (
        ticker_stream_after.get("subscribers", [])
        if isinstance(ticker_stream_after, Mapping)
        else []
    )
    attachments_after = (
        subscribers_after[0].get("attachments", [])
        if subscribers_after and isinstance(subscribers_after[0], Mapping)
        else []
    )
    assert [attachment.get("source") for attachment in attachments_after] == ["beta"]

    with pytest.raises(SubscriptionNotFoundError):
        await service.remove_subscription(
            alpha_config.subscription_id,
            owner_id="owner",
            streams=("ticker",),
            source="alpha",
        )

    await service.remove_subscription(
        alpha_config.subscription_id,
        owner_id="owner",
        streams=("ticker",),
        source="beta",
    )

    assert alpha_config.subscription_id not in service._subscriptions
    passive_record = service._passive_configs.get(alpha_config.subscription_id)
    assert passive_record is not None
    assert passive_record.owners == {}

    await service.shutdown()


@pytest.mark.anyio
async def test_remove_subscription_disables_streams_for_specific_source(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    contract = make_stock_contract("AAPL", "NASDAQ")

    ticker_config = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract=contract,
        enable_dom=False,
        enable_ticker=True,
        enable_bars=False,
        metadata={"source": "ws-a"},
    )
    await service.upsert_subscription(ticker_config, owner_id="owner")
    await asyncio.wait_for(fake_ib.wait_for_price(contract), timeout=1)

    bars_config = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract=contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        metadata={"source": "ws-b"},
    )
    await service.upsert_subscription(bars_config, owner_id="owner")
    await asyncio.wait_for(fake_ib.wait_for_bars(contract), timeout=1)

    owners = service._subscription_owners[ticker_config.subscription_id]
    owner_state = owners["owner"]
    assert owner_state.reference_count == 2
    assert owner_state.ticker == 1
    assert owner_state.bars == 1

    await service.remove_subscription(
        ticker_config.subscription_id,
        owner_id="owner",
        streams=("ticker",),
        source="ws-a",
    )

    owners_after_ticker = service._subscription_owners[ticker_config.subscription_id]
    owner_state_after_ticker = owners_after_ticker["owner"]
    assert owner_state_after_ticker.reference_count == 1
    assert owner_state_after_ticker.ticker == 0
    assert owner_state_after_ticker.bars == 1
    latest_attachment = owner_state_after_ticker.latest_attachment
    assert latest_attachment is not None and latest_attachment.source == "ws-b"

    handle = service._subscriptions[ticker_config.subscription_id]
    assert handle.config.enable_ticker is False
    assert handle.config.enable_bars is True

    await service.remove_subscription(
        ticker_config.subscription_id,
        owner_id="owner",
        streams=("bars",),
        source="ws-b",
    )

    assert ticker_config.subscription_id not in service._subscriptions
    assert ticker_config.subscription_id in service._passive_configs
    passive_record = service._passive_configs[ticker_config.subscription_id]
    assert passive_record.config.enable_bars is False
    assert passive_record.config.enable_ticker is False
    assert passive_record.owners == {}

    await service.shutdown()


@pytest.mark.anyio
async def test_market_data_service_publishes_depth_and_price(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_REDIS_DOM_CHANNEL": "market.dom",
            "MARKET_DATA_REDIS_TICKER_CHANNEL": "market.ticker",
            "MARKET_DATA_REDIS_CHANNEL_PREFIX": "md.",
            "MARKET_DATA_DEFAULT_DEPTH_ROWS": 5,
            "MARKET_DATA_DOM_THROTTLE_SECONDS": 0.0,
            "MARKET_DATA_PRICE_THROTTLE_SECONDS": 0.0,
            "MARKET_DATA_AUTO_RESTART": False,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    es_contract = make_future_contract("ES", "CME")
    aapl_contract = make_stock_contract("AAPL", "NASDAQ")

    dom_subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=es_contract,
        enable_ticker=False,
        depth_rows=3,
        metadata={"venue": "CME"},
    )
    price_subscription = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        contract=aapl_contract,
        enable_dom=False,
        enable_ticker=True,
        metadata={"venue": "NASDAQ"},
    )

    dom_result = await service.upsert_subscription(dom_subscription)
    price_result = await service.upsert_subscription(price_subscription)

    assert dom_result.subscription_id == dom_subscription.subscription_id
    assert price_result.subscription_id == price_subscription.subscription_id
    dom_id = dom_result.subscription_id
    price_id = price_result.subscription_id

    await fake_ib.wait_for_depth(es_contract)
    await fake_ib.wait_for_price(aapl_contract)

    snapshot = DOMSnapshot(
        bids=(
            DOMLevel(price=4520.25, size=3, market_maker="MM1", position=0),
            DOMLevel(price=4520.0, size=2, market_maker="MM2", position=1),
        ),
        asks=(
            DOMLevel(price=4520.75, size=1.5, market_maker="MM3", position=0),
            DOMLevel(price=4521.0, size=1.0, market_maker="MM4", position=1),
        ),
        timestamp=datetime(2024, 5, 21, tzinfo=timezone.utc),
    )
    await fake_ib.push_depth(es_contract, snapshot)

    price_tick = RealTimePrice(
        symbol="AAPL",
        bid=190.1,
        ask=190.2,
        last=190.15,
        last_size=50,
        close=189.5,
        timestamp=datetime(2024, 5, 21, 12, 30, tzinfo=timezone.utc),
        bid_size=80,
        ask_size=120,
        open=188.0,
        high=191.0,
        low=187.5,
        volume=12345,
    )
    await fake_ib.push_price(aapl_contract, price_tick)

    await asyncio.sleep(0.05)

    assert len(publisher.messages) == 2
    dom_channel, dom_payload = publisher.messages[0]
    expected_dom_channel = dom_subscription.dom_channel_name(settings)
    assert expected_dom_channel.endswith(f"-{dom_id}")
    assert dom_channel == expected_dom_channel
    assert dom_payload["subscription_id"] == dom_id
    assert dom_payload["symbol"] == "ES"
    assert dom_payload["sec_type"] == "FUT"
    assert dom_payload["best_bid"]["price"] == 4520.25
    assert dom_payload["best_ask"]["price"] == 4520.75
    assert dom_payload["mid_price"] == pytest.approx((4520.25 + 4520.75) / 2)
    assert dom_payload["total_bid_size"] == pytest.approx(5)
    assert dom_payload["metadata"]["venue"] == "CME"
    assert dom_payload["exchanges"] == []
    assert dom_payload["price_scale"] == pytest.approx(1.0)
    assert dom_payload["price_scale_source"] == "default"
    assert dom_payload["metadata"]["price_scale"] == pytest.approx(1.0)

    price_channel, price_payload = publisher.messages[1]
    expected_price_channel = price_subscription.ticker_channel_name(settings)
    assert expected_price_channel.endswith(f"-{price_id}")
    assert price_channel == expected_price_channel
    assert price_payload["subscription_id"] == price_id
    assert price_payload["symbol"] == "AAPL"
    assert price_payload["mid_price"] == pytest.approx((190.1 + 190.2) / 2)
    assert price_payload["spread"] == pytest.approx(0.10000000000002274)
    assert price_payload["bid_size"] == 80
    assert price_payload["volume"] == 12345
    assert price_payload["metadata"]["venue"] == "NASDAQ"
    assert price_payload["price_scale"] == pytest.approx(1.0)
    assert price_payload["price_scale_source"] == "default"
    assert price_payload["metadata"]["price_scale"] == pytest.approx(1.0)

    latest_dom = await service.get_latest_dom(dom_id)
    latest_price = await service.get_latest_price(price_id)
    assert latest_dom == dom_payload
    assert latest_price == price_payload

    await service.shutdown()


@pytest.mark.anyio
async def test_dom_publication_continues_when_persistence_fails(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_REDIS_DOM_CHANNEL": "market.dom",
            "MARKET_DATA_REDIS_CHANNEL_PREFIX": "md.",
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_DOM_THROTTLE_SECONDS": 0.0,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    persistence = ExplodingPersistenceWorker()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
        persistence=persistence,
    )

    es_contract = make_future_contract("ES", "CME")
    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        contract=es_contract,
        depth_rows=2,
    )

    result = await service.upsert_subscription(subscription)
    sub_id = result.subscription_id

    await asyncio.wait_for(fake_ib.wait_for_depth(es_contract), timeout=1)

    snapshot = DOMSnapshot(
        bids=(DOMLevel(price=4800.0, size=1.0, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=4800.5, size=1.5, market_maker="MM2", position=0),),
        timestamp=datetime(2024, 6, 1, tzinfo=timezone.utc),
    )
    await fake_ib.push_depth(es_contract, snapshot)

    async def wait_for_dom_message() -> None:
        while not publisher.messages:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait_for_dom_message(), timeout=0.5)

    assert len(publisher.messages) == 1
    channel, payload = publisher.messages[0]
    assert channel == subscription.dom_channel_name(settings)
    assert payload["subscription_id"] == sub_id
    assert payload["symbol"] == "ES"
    assert service.persistence_degraded is True
    assert persistence.dom_calls == 1

    await service.shutdown()


@pytest.mark.anyio
async def test_bar_publication_continues_when_persistence_fails(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_REDIS_BAR_CHANNEL": "market.bar",
            "MARKET_DATA_REDIS_CHANNEL_PREFIX": "md.",
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_BAR_THROTTLE_SECONDS": 0.0,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    persistence = ExplodingPersistenceWorker()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
        persistence=persistence,
    )

    cl_contract = make_future_contract("CL", "NYMEX")
    subscription = MarketDataSubscription(
        symbol="CL",
        sec_type="FUT",
        exchange="NYMEX",
        contract=cl_contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
    )

    result = await service.upsert_subscription(subscription)
    sub_id = result.subscription_id

    await asyncio.wait_for(fake_ib.wait_for_bars(cl_contract), timeout=1)

    bar = HistoricalBar(
        time=datetime(2024, 6, 1, 12, 0, tzinfo=timezone.utc),
        open=70.0,
        high=71.0,
        low=69.5,
        close=70.5,
        volume=1500,
        wap=70.2,
        count=10,
    )
    await fake_ib.push_bar(cl_contract, bar)

    async def wait_for_bar_message() -> None:
        while not publisher.messages:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait_for_bar_message(), timeout=0.5)

    assert len(publisher.messages) == 1
    channel, payload = publisher.messages[0]
    assert channel == subscription.bar_channel_name(settings)
    assert payload["subscription_id"] == sub_id
    assert payload["bar"]["close"] == pytest.approx(70.5)
    assert service.persistence_degraded is True
    assert persistence.bar_calls == 1

    await service.shutdown()


def test_compute_dom_metrics_includes_sec_type(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory()
    service = MarketDataService(settings)
    subscription = MarketDataSubscription(symbol="MNQ", sec_type="FUT")
    handle = _SubscriptionHandle(service, subscription, contract=None)
    payload = {
        "subscription_id": subscription.subscription_id,
        "symbol": subscription.symbol,
        "sec_type": subscription.sec_type,
        "exchange": subscription.exchange,
        "currency": subscription.currency,
        "timestamp": "2024-05-21T00:00:00+00:00",
        "bids": [{"price": 100.0, "size": 1.0}],
        "asks": [{"price": 100.5, "size": 2.0}],
        "best_bid": {"price": 100.0, "size": 1.0},
        "best_ask": {"price": 100.5, "size": 2.0},
        "mid_price": 100.25,
        "spread": 0.5,
        "total_bid_size": 1.0,
        "total_ask_size": 2.0,
        "metadata": {},
        "exchanges": [],
    }

    metrics = service._compute_dom_metrics(handle, payload)

    assert metrics
    assert metrics["sec_type"] == "FUT"
    assert metrics["subscription_id"] == subscription.subscription_id


@pytest.mark.anyio
async def test_list_active_serializes_subscriber_timestamps(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory()
    service = MarketDataService(settings)
    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=True,
        enable_ticker=False,
        enable_bars=False,
    )
    owner_id = "alpha"
    owner_state = SubscriptionFeatureState()
    owner_state.add_reference(owner_id, subscription)
    owner_state.record_activity(
        "dom", timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    service._subscription_owners[subscription.subscription_id] = {
        owner_id: owner_state
    }
    handle = _SubscriptionHandle(service, subscription, contract=None)
    service._subscriptions[subscription.subscription_id] = handle

    snapshots = await service.list_active()
    assert snapshots, "Expected list_active to return a snapshot"
    snapshot = snapshots[0]
    owner_payload = snapshot.owners.get(owner_id)
    assert owner_payload is not None
    attachments = owner_payload.get("attachments", [])
    assert attachments, "Expected owner attachments to include entries"
    latest_attachment = attachments[-1]
    subscribed_iso = latest_attachment["subscribed_at"]
    pushed_iso = latest_attachment["pushed_at"]
    assert datetime.fromisoformat(subscribed_iso).tzinfo is not None
    assert datetime.fromisoformat(pushed_iso).tzinfo is not None
    dom_stream = snapshot.streams.get("dom") or {}
    dom_subscribers = dom_stream.get("subscribers", [])
    assert dom_subscribers, "Expected DOM subscribers to be populated"
    dom_entry = dom_subscribers[0]
    assert datetime.fromisoformat(dom_entry["subscribed_at"]).tzinfo is not None
    assert datetime.fromisoformat(dom_entry["pushed_at"]).tzinfo is not None

    await service.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error_message",
    [
        "Error 10092: deep market data is not supported",
        "error 10089: market data entitlement missing",
    ],
)
async def test_dom_stream_publishes_placeholder_when_depth_unsupported(
    market_data_service_settings_factory,
    error_message,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_REDIS_DOM_CHANNEL": "market.dom",
            "MARKET_DATA_REDIS_CHANNEL_PREFIX": "md.",
            "MARKET_DATA_AUTO_RESTART": True,
            "MARKET_DATA_RESTART_DELAY_SECONDS": 0.01,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = UnsupportedDepthIBClient(error_message)
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    caplog.set_level(logging.WARNING, logger="src.market_data.service")

    es_contract = make_future_contract("ES", "CME")

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=es_contract,
        enable_ticker=False,
        enable_bars=False,
        depth_rows=3,
    )

    result = await service.upsert_subscription(subscription)
    sub_id = result.subscription_id

    async def wait_for_placeholder() -> None:
        while not publisher.messages:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait_for_placeholder(), 0.5)

    assert len(publisher.messages) == 1
    channel, payload = publisher.messages[0]
    expected_channel = subscription.dom_channel_name(settings)
    assert channel == expected_channel
    assert payload["subscription_id"] == sub_id
    assert payload["symbol"] == subscription.symbol
    assert payload["status"] == "no_data"
    assert payload["reason"] == "ib_dom_unsupported"
    assert payload["depth"] == 3

    await asyncio.sleep(0.05)

    assert len(fake_ib.stream_market_depth_calls) == 1

    assert any(
        "Depth stream unsupported" in record.message
        and ("10092" in record.message or "10089" in record.message)
        for record in caplog.records
    )

    latest_dom = await service.get_latest_dom(sub_id)
    assert latest_dom == payload

    await service.shutdown()


@pytest.mark.anyio
async def test_dom_permission_failure_disables_dom_and_prevents_restart(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": True,
            "MARKET_DATA_RESTART_DELAY_SECONDS": 0.01,
        }
    )
    fake_ib = UnsupportedDepthIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
    )

    es_contract = make_future_contract("ES", "CME")

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=es_contract,
        enable_ticker=False,
    )

    try:
        await service.upsert_subscription(subscription)
        await asyncio.sleep(0.05)

        assert len(fake_ib.stream_market_depth_calls) == 1

        active_configs = await service.list_active()
        assert len(active_configs) == 1
        snapshot = active_configs[0]
        assert snapshot.config.subscription_id == subscription.subscription_id
        assert not snapshot.config.enable_dom
        assert subscription.enable_dom is False

        call_count = len(fake_ib.stream_market_depth_calls)
        result = await service.upsert_subscription(subscription)
        assert result.subscription_id == subscription.subscription_id
        assert not result.created_new_stream

        await asyncio.sleep(0.05)

        assert len(fake_ib.stream_market_depth_calls) == call_count
    finally:
        await service.shutdown()


@pytest.mark.anyio
async def test_price_tick_sentinel_values_are_dropped(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_DOM_THROTTLE_SECONDS": 0.0,
            "MARKET_DATA_PRICE_THROTTLE_SECONDS": 0.0,
            "MARKET_DATA_AUTO_RESTART": False,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    aapl_contract = make_stock_contract("AAPL", "NASDAQ")

    subscription = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        currency="USD",
        contract=aapl_contract,
        enable_dom=False,
        enable_ticker=True,
    )

    result = await service.upsert_subscription(subscription)
    sub_id = result.subscription_id

    await fake_ib.wait_for_price(aapl_contract)

    raw_ticker = SimpleNamespace(
        contract=SimpleNamespace(symbol="AAPL"),
        bid=-1,
        ask=-1,
        last=-1,
        lastSize=-1,
        close=-1,
        bidSize=-1,
        askSize=-1,
        open=-1,
        high=-1,
        low=-1,
        volume=-1,
    )
    price_tick = _build_realtime_price(raw_ticker)

    assert price_tick.bid is None
    assert price_tick.ask is None
    assert price_tick.last is None
    assert price_tick.last_size is None
    assert price_tick.close is None
    assert price_tick.bid_size is None
    assert price_tick.ask_size is None
    assert price_tick.open is None
    assert price_tick.high is None
    assert price_tick.low is None
    assert price_tick.volume is None

    await fake_ib.push_price(aapl_contract, price_tick)

    await asyncio.sleep(0.05)

    assert len(publisher.messages) == 1
    channel, payload = publisher.messages[0]
    expected_channel = subscription.ticker_channel_name(settings)
    assert expected_channel.endswith(f"-{sub_id}")
    assert channel == expected_channel
    assert payload["subscription_id"] == sub_id
    assert payload["symbol"] == "AAPL"
    assert payload["bid"] is None
    assert payload["ask"] is None
    assert payload["last"] is None
    assert payload["last_size"] is None
    assert payload["close"] is None
    assert payload["bid_size"] is None
    assert payload["ask_size"] is None
    assert payload["open"] is None
    assert payload["high"] is None
    assert payload["low"] is None
    assert payload["volume"] is None

    latest_price = await service.get_latest_price(sub_id)
    assert latest_price == payload

    await service.shutdown()


@pytest.mark.anyio
async def test_price_normalization_rules_scale_payloads(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_PRICE_NORMALIZATION_RULES": {"FUT:MNQ": 0.5},
            "MARKET_DATA_DOM_THROTTLE_SECONDS": 0.0,
            "MARKET_DATA_PRICE_THROTTLE_SECONDS": 0.0,
            "MARKET_DATA_AUTO_RESTART": False,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    mnq_contract = make_future_contract("MNQ", "CME")

    subscription = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=mnq_contract,
        depth_rows=2,
    )

    sub_result = await service.upsert_subscription(subscription)
    sub_id = sub_result.subscription_id

    await fake_ib.wait_for_depth(mnq_contract)
    await fake_ib.wait_for_price(mnq_contract)

    snapshot = DOMSnapshot(
        bids=(
            DOMLevel(price=17400.0, size=1.0, market_maker="MM1", position=0),
            DOMLevel(price=17399.5, size=2.0, market_maker="MM2", position=1),
        ),
        asks=(
            DOMLevel(price=17400.5, size=1.5, market_maker="MM3", position=0),
            DOMLevel(price=17401.0, size=1.0, market_maker="MM4", position=1),
        ),
        timestamp=datetime(2024, 5, 21, 12, 0, tzinfo=timezone.utc),
    )
    await fake_ib.push_depth(mnq_contract, snapshot)

    price_tick = RealTimePrice(
        symbol="MNQ",
        bid=17400.0,
        ask=17400.5,
        last=17400.25,
        last_size=10,
        close=17380.5,
        timestamp=datetime(2024, 5, 21, 12, 1, tzinfo=timezone.utc),
        bid_size=8,
        ask_size=9,
        open=17350.0,
        high=17410.0,
        low=17340.0,
        volume=420,
    )
    await fake_ib.push_price(mnq_contract, price_tick)

    await asyncio.sleep(0.05)

    assert len(publisher.messages) == 2

    expected_dom_channel = subscription.dom_channel_name(settings)
    assert expected_dom_channel.endswith(f"-{subscription.subscription_id}")
    expected_ticker_channel = subscription.ticker_channel_name(settings)
    assert expected_ticker_channel.endswith(
        f"-{subscription.subscription_id}"
    )
    dom_payload = next(
        payload for channel, payload in publisher.messages if channel == expected_dom_channel
    )
    ticker_payload = next(
        payload
        for channel, payload in publisher.messages
        if channel == expected_ticker_channel
    )

    assert dom_payload["subscription_id"] == sub_id
    assert dom_payload["price_scale"] == pytest.approx(0.5)
    assert dom_payload["metadata"]["price_scale_source"].startswith("rule.")
    assert dom_payload["best_bid"]["price"] == pytest.approx(8700.0)
    assert dom_payload["best_ask"]["price"] == pytest.approx(8700.25)
    assert dom_payload["mid_price"] == pytest.approx(8700.125)

    assert ticker_payload["price_scale"] == pytest.approx(0.5)
    assert ticker_payload["bid"] == pytest.approx(8700.0)
    assert ticker_payload["ask"] == pytest.approx(8700.25)
    assert ticker_payload["last"] == pytest.approx(8700.125)
    assert ticker_payload["close"] == pytest.approx(8690.25)
    assert ticker_payload["mid_price"] == pytest.approx(8700.125)
    assert ticker_payload["spread"] == pytest.approx(0.25)

    await service.shutdown()


@pytest.mark.anyio
async def test_throttle_controls_publish_frequency(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_DOM_THROTTLE_SECONDS": 0.05,
            "MARKET_DATA_PRICE_THROTTLE_SECONDS": 0.05,
            "MARKET_DATA_AUTO_RESTART": False,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    es_contract = make_base_contract("ES", "STK")

    subscription = MarketDataSubscription(
        symbol="ES",
        contract=es_contract,
        enable_ticker=False,
        dom_throttle_seconds=0.05,
    )
    sub_result = await service.upsert_subscription(subscription)
    sub_id = sub_result.subscription_id
    await fake_ib.wait_for_depth(es_contract)

    base_time = datetime(2024, 5, 21, tzinfo=timezone.utc)
    snapshot1 = DOMSnapshot(
        bids=(DOMLevel(price=100.0, size=1, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=100.5, size=2, market_maker="MM2", position=0),),
        timestamp=base_time,
    )
    snapshot2 = DOMSnapshot(
        bids=(DOMLevel(price=100.1, size=1, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=100.6, size=2, market_maker="MM2", position=0),),
        timestamp=base_time + timedelta(milliseconds=10),
    )
    snapshot3 = DOMSnapshot(
        bids=(DOMLevel(price=100.2, size=1, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=100.7, size=2, market_maker="MM2", position=0),),
        timestamp=base_time + timedelta(milliseconds=120),
    )

    await fake_ib.push_depth(es_contract, snapshot1)
    await fake_ib.push_depth(es_contract, snapshot2)
    await asyncio.sleep(0.06)
    await fake_ib.push_depth(es_contract, snapshot3)

    await asyncio.sleep(0.1)

    assert len(publisher.messages) == 2
    first_payload = publisher.messages[0][1]
    second_payload = publisher.messages[1][1]
    assert first_payload["timestamp"] == snapshot1.timestamp.isoformat()
    assert second_payload["timestamp"] == snapshot3.timestamp.isoformat()
    assert first_payload["exchanges"] == []
    assert second_payload["exchanges"] == []

    latest_dom = await service.get_latest_dom(sub_id)
    assert latest_dom == second_payload

    await service.shutdown()


@pytest.mark.anyio
async def test_market_data_service_streams_bars(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_REDIS_BAR_CHANNEL": "market.bar",
            "MARKET_DATA_REDIS_CHANNEL_PREFIX": "md.",
            "MARKET_DATA_BAR_THROTTLE_SECONDS": 0.0,
            "MARKET_DATA_AUTO_RESTART": False,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    cl_contract = make_future_contract("CL", "NYMEX")
    historical = [
        HistoricalBar(
            time=datetime(2024, 5, 21, 0, 0, tzinfo=timezone.utc),
            open=70.0,
            high=71.0,
            low=69.5,
            close=70.5,
            volume=1000,
            wap=70.2,
            count=10,
        ),
        HistoricalBar(
            time=datetime(2024, 5, 21, 0, 1, tzinfo=timezone.utc),
            open=70.5,
            high=71.5,
            low=70.25,
            close=71.0,
            volume=1200,
            wap=70.8,
            count=12,
        ),
    ]
    fake_ib.historical_data[cl_contract] = historical

    subscription = MarketDataSubscription(
        symbol="CL",
        sec_type="FUT",
        exchange="NYMEX",
        contract=cl_contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        metadata={"venue": "NYMEX"},
        bar_size="1 min",
        bar_duration="1 D",
    )

    sub_result = await service.upsert_subscription(subscription)
    sub_id = sub_result.subscription_id
    history = await service.get_historical_bars(sub_id)
    assert history is not None
    assert len(history) == 2
    assert history[0]["open"] == pytest.approx(70.0)

    await fake_ib.wait_for_bars(cl_contract)

    live_bar = HistoricalBar(
        time=datetime(2024, 5, 21, 0, 2, tzinfo=timezone.utc),
        open=71.0,
        high=71.75,
        low=70.9,
        close=71.5,
        volume=1500,
        wap=71.2,
        count=14,
    )
    await fake_ib.push_bar(cl_contract, live_bar)

    await asyncio.sleep(0.05)

    assert len(publisher.messages) >= 2
    snapshot_channel, snapshot_payload = publisher.messages[0]
    expected_bar_channel = subscription.bar_channel_name(settings)
    assert expected_bar_channel.endswith(f"-{subscription.subscription_id}")
    assert snapshot_channel == expected_bar_channel
    assert snapshot_payload["is_snapshot"] is True
    assert len(snapshot_payload["bars"]) == 2

    update_channel, update_payload = publisher.messages[-1]
    assert update_channel == expected_bar_channel
    assert update_payload["is_snapshot"] is False
    assert update_payload["bar"]["close"] == pytest.approx(71.5)
    latest_bar = await service.get_latest_bar(sub_id)
    assert latest_bar is not None
    assert latest_bar["timestamp"].startswith("2024-05-21T00:02:00")

    await fake_ib.stop_bars(cl_contract)
    await service.shutdown()


@pytest.mark.anyio
async def test_bar_history_is_trimmed_to_configured_limit(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_MAX_IN_MEMORY_BARS": 3,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    contract = make_future_contract("CL", "NYMEX")
    subscription = MarketDataSubscription(
        symbol="CL",
        sec_type="FUT",
        exchange="NYMEX",
        contract=contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_size="1 min",
        bar_duration="1 D",
    )

    sub_result = await service.upsert_subscription(subscription)
    sub_id = sub_result.subscription_id
    await fake_ib.wait_for_bars(contract)

    base_time = datetime(2024, 5, 21, tzinfo=timezone.utc)
    for index in range(5):
        bar = HistoricalBar(
            time=base_time + timedelta(minutes=index),
            open=70.0 + index,
            high=70.5 + index,
            low=69.5 + index,
            close=70.25 + index,
            volume=1000 + (index * 10),
            wap=70.1 + index,
            count=10 + index,
        )
        await fake_ib.push_bar(contract, bar)
        await asyncio.sleep(0.01)

    await asyncio.sleep(0.05)

    history = await service.get_historical_bars(sub_id)
    assert history is not None
    assert len(history) == 3
    assert history[0]["timestamp"].startswith("2024-05-21T00:02:00")
    assert history[-1]["timestamp"].startswith("2024-05-21T00:04:00")

    await fake_ib.stop_bars(contract)
    await service.shutdown()


@pytest.mark.anyio
async def test_bar_history_can_be_disabled(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_MAX_IN_MEMORY_BARS": 0,
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    contract = make_future_contract("CL", "NYMEX")
    subscription = MarketDataSubscription(
        symbol="CL",
        sec_type="FUT",
        exchange="NYMEX",
        contract=contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_size="1 min",
        bar_duration="1 D",
    )

    sub_result = await service.upsert_subscription(subscription)
    sub_id = sub_result.subscription_id
    await fake_ib.wait_for_bars(contract)

    base_time = datetime(2024, 5, 21, tzinfo=timezone.utc)
    for index in range(3):
        bar = HistoricalBar(
            time=base_time + timedelta(minutes=index),
            open=70.0 + index,
            high=70.5 + index,
            low=69.5 + index,
            close=70.25 + index,
            volume=1000 + (index * 10),
            wap=70.1 + index,
            count=10 + index,
        )
        await fake_ib.push_bar(contract, bar)
        await asyncio.sleep(0.01)

    await asyncio.sleep(0.05)

    history = await service.get_historical_bars(sub_id)
    assert history == []
    latest_bar = await service.get_latest_bar(sub_id)
    assert latest_bar is not None

    await fake_ib.stop_bars(contract)
    await service.shutdown()


@pytest.mark.anyio
async def test_preloaded_bar_history_is_truncated_and_window_stable(
    market_data_service_settings_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_MAX_IN_MEMORY_BARS": 2,
            "MARKET_DATA_DEFAULT_BAR_DURATION": "3 m",
        }
    )
    publisher = RecordingPublisher()
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=publisher,
    )

    contract = make_future_contract("CL", "NYMEX")
    base_time = datetime.now(timezone.utc) - timedelta(minutes=2)
    preloaded_bars = [
        _bar_to_dict(
            HistoricalBar(
                time=base_time + timedelta(minutes=index),
                open=70.0 + index,
                high=71.0 + index,
                low=69.5 + index,
                close=70.5 + index,
                volume=1000 + (index * 10),
                wap=70.2 + index,
                count=10 + index,
            )
        )
        for index in range(4)
    ]

    async def load_redis_bars(
        self,
        handle: _SubscriptionHandle,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        return list(preloaded_bars)

    async def load_cached_bars(
        self,
        handle: _SubscriptionHandle,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        return []

    redis_writes: list[list[Mapping[str, Any]]] = []

    async def write_bars_to_redis(
        self, handle: _SubscriptionHandle, bars: list[Mapping[str, Any]], timeframe: str
    ) -> None:
        redis_writes.append(list(bars))

    monkeypatch.setattr(
        service, "_load_redis_bars", load_redis_bars.__get__(service, MarketDataService)
    )
    monkeypatch.setattr(
        service, "_load_cached_bars", load_cached_bars.__get__(service, MarketDataService)
    )
    monkeypatch.setattr(
        service,
        "_write_bars_to_redis",
        write_bars_to_redis.__get__(service, MarketDataService),
    )

    subscription = MarketDataSubscription(
        symbol="CL",
        sec_type="FUT",
        exchange="NYMEX",
        contract=contract,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_timeframe="bar_1m",
        bar_size="1 min",
        bar_duration="3 m",
    )

    sub_result = await service.upsert_subscription(subscription)
    sub_id = sub_result.subscription_id

    history = await service.get_historical_bars(sub_id)
    assert history is not None
    assert len(history) == 2
    assert history[0]["timestamp"] == preloaded_bars[-2]["timestamp"]
    assert history[1]["timestamp"] == preloaded_bars[-1]["timestamp"]

    assert redis_writes and len(redis_writes[-1]) == 2
    assert publisher.messages
    snapshot_channel, snapshot_payload = publisher.messages[0]
    assert snapshot_channel == subscription.bar_channel_name(settings)
    assert snapshot_payload["is_snapshot"] is True
    assert len(snapshot_payload["bars"]) == 2

    await fake_ib.wait_for_bars(contract)
    live_bar = HistoricalBar(
        time=base_time + timedelta(minutes=4),
        open=74.0,
        high=74.5,
        low=73.5,
        close=74.25,
        volume=1100,
        wap=74.1,
        count=16,
    )
    await fake_ib.push_bar(contract, live_bar)
    await asyncio.sleep(0.05)

    updated_history = await service.get_historical_bars(sub_id)
    assert updated_history is not None
    assert len(updated_history) == 2
    assert updated_history[0]["timestamp"] == preloaded_bars[-1]["timestamp"]
    assert updated_history[1]["timestamp"] == _bar_to_dict(live_bar)["timestamp"]

    await fake_ib.stop_bars(contract)
    await service.shutdown()


@pytest.mark.anyio
async def test_bootstrap_reads_bounded_redis_slice(
    market_data_service_settings_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_MAX_IN_MEMORY_BARS": 10,
        }
    )
    service = MarketDataService(settings, publisher=RecordingPublisher())

    subscription = MarketDataSubscription(
        symbol="AAPL",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_timeframe="bar_1s",
        bar_size="1 secs",
        bar_duration="5 s",
        contract=make_stock_contract("AAPL", "NASDAQ"),
    )

    base_start = datetime.now(timezone.utc) - timedelta(seconds=499)
    redis_bars = [
        {
            "timestamp": (base_start + timedelta(seconds=index)).isoformat(),
            "open": 100.0 + index,
            "high": 101.0 + index,
            "low": 99.5 + index,
            "close": 100.5 + index,
            "volume": 1000 + index,
        }
        for index in range(500)
    ]
    payloads = [serialize_message(bar) for bar in redis_bars]

    class RecordingRedisClient:
        def __init__(self, messages: list[bytes | str]) -> None:
            self.messages = messages
            self.lrange_calls: list[tuple[int, int]] = []

        async def llen(self, key: str) -> int:
            return len(self.messages)

        async def lrange(self, key: str, start: int, end: int):
            self.lrange_calls.append((start, end))
            start_index = start if start >= 0 else len(self.messages) + start
            if start_index < 0:
                start_index = 0
            end_index = len(self.messages) if end == -1 else end + 1
            return self.messages[start_index:end_index]

    redis_client = RecordingRedisClient(payloads)

    async def fake_get_redis_client(self: MarketDataService) -> RecordingRedisClient:
        return redis_client

    async def fake_load_cached_bars(
        self: MarketDataService,
        handle: _SubscriptionHandle,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        return []

    async def fake_write_bars_to_redis(
        self: MarketDataService,
        handle: _SubscriptionHandle,
        bars: list[Mapping[str, Any]],
        timeframe: str,
    ) -> None:
        return None

    monkeypatch.setattr(
        service,
        "_get_redis_client",
        fake_get_redis_client.__get__(service, MarketDataService),
    )
    monkeypatch.setattr(
        service,
        "_load_cached_bars",
        fake_load_cached_bars.__get__(service, MarketDataService),
    )
    monkeypatch.setattr(
        service,
        "_write_bars_to_redis",
        fake_write_bars_to_redis.__get__(service, MarketDataService),
    )

    duration = _parse_duration(subscription.resolved_bar_duration(settings))
    interval = _timeframe_interval(subscription.resolved_bar_timeframe(settings))
    duration_seconds = max(duration.total_seconds(), 0.0)
    interval_seconds = max(interval.total_seconds(), 1.0)
    bars_needed = max(1, math.ceil(duration_seconds / interval_seconds) + 2)
    redis_limit = service._resolve_redis_bar_limit(subscription)
    expected_slice = min(bars_needed, redis_limit) if redis_limit is not None else bars_needed

    upsert_result = await service.upsert_subscription(subscription)
    history = await service.get_historical_bars(upsert_result.subscription_id)

    assert redis_client.lrange_calls
    assert redis_client.lrange_calls[0] == (-expected_slice, -1)
    assert history is not None
    assert len(history) <= expected_slice
    assert len(history) <= settings.max_in_memory_bars
    assert len(history) < len(redis_bars)

    await service.shutdown()


@pytest.mark.anyio
async def test_upsert_subscription_raises_when_resolver_returns_none(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: None,
    )

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=True,
        enable_ticker=True,
        enable_bars=True,
    )

    with pytest.raises(MarketDataServiceError, match="Contract resolver returned None"):
        await service.upsert_subscription(subscription)

    assert subscription.contract is None
    assert fake_ib.stream_market_depth_calls == []
    assert fake_ib.stream_real_time_price_calls == []
    assert fake_ib.stream_historical_bars_calls == []


@pytest.mark.anyio
async def test_get_latest_ticker_snapshot_without_active_subscription(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    aapl_contract = make_stock_contract("AAPL", "NASDAQ")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: aapl_contract,
    )

    fetch_task = asyncio.create_task(
        service.get_latest_ticker_by_symbol(
            "AAPL",
            sec_type="STK",
            exchange="NASDAQ",
            ensure_snapshot=True,
            snapshot=True,
        )
    )

    await fake_ib.wait_for_price(aapl_contract)
    tick = RealTimePrice(
        symbol="AAPL",
        bid=101.0,
        ask=101.2,
        last=101.1,
        last_size=5,
        close=100.5,
        timestamp=datetime(2024, 5, 21, 12, 0, tzinfo=timezone.utc),
        bid_size=10,
        ask_size=12,
        open=100.0,
        high=102.0,
        low=99.5,
        volume=1000,
    )
    await fake_ib.push_price(aapl_contract, tick)

    result = await fetch_task
    assert result is not None
    assert result["bid"] == pytest.approx(101.0)
    assert result["ask"] == pytest.approx(101.2)
    assert fake_ib.stream_real_time_price_calls == [(aapl_contract, True)]

    cached = await service.get_latest_ticker_by_symbol(
        "AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        ensure_snapshot=False,
    )
    assert cached == result

    await service.shutdown()


@pytest.mark.anyio
async def test_get_latest_dom_snapshot_without_active_subscription(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_DEFAULT_DEPTH_ROWS": 5,
        }
    )
    fake_ib = FakeIBClient()
    es_contract = make_future_contract("ES", "CME")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: es_contract,
    )

    fetch_task = asyncio.create_task(
        service.get_latest_dom_by_symbol(
            "ES",
            sec_type="FUT",
            exchange="CME",
            ensure_snapshot=True,
            depth_rows=5,
        )
    )

    await fake_ib.wait_for_depth(es_contract)
    snapshot = DOMSnapshot(
        bids=(DOMLevel(price=4520.25, size=3.0, market_maker="MM1", position=0),),
        asks=(DOMLevel(price=4520.75, size=2.0, market_maker="MM2", position=0),),
        timestamp=datetime(2024, 5, 21, 12, 0, tzinfo=timezone.utc),
    )
    await fake_ib.push_depth(es_contract, snapshot)

    result = await fetch_task
    assert result is not None
    assert result["best_bid"]["price"] == pytest.approx(4520.25)
    assert result["best_ask"]["price"] == pytest.approx(4520.75)
    assert fake_ib.stream_market_depth_calls == [(es_contract, 5)]

    cached = await service.get_latest_dom_by_symbol(
        "ES",
        sec_type="FUT",
        exchange="CME",
        ensure_snapshot=False,
    )
    assert cached == result

    await service.shutdown()


@pytest.mark.anyio
async def test_get_latest_bar_snapshot_without_active_subscription(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    cl_contract = make_future_contract("CL", "NYMEX")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: cl_contract,
    )

    fake_ib.historical_data[cl_contract] = [
        HistoricalBar(
            time=datetime(2024, 5, 21, 0, 0, tzinfo=timezone.utc),
            open=70.0,
            high=71.0,
            low=69.5,
            close=70.5,
            volume=1000,
            wap=70.2,
            count=10,
        ),
        HistoricalBar(
            time=datetime(2024, 5, 21, 0, 1, tzinfo=timezone.utc),
            open=70.5,
            high=71.5,
            low=70.25,
            close=71.5,
            volume=1200,
            wap=70.8,
            count=12,
        ),
    ]

    result = await service.get_latest_bar_by_symbol(
        "CL",
        sec_type="FUT",
        exchange="NYMEX",
        currency="USD",
        ensure_snapshot=True,
    )

    assert result is not None
    assert result["close"] == pytest.approx(71.5)
    assert fake_ib.get_historical_data_calls == [
        (
            cl_contract,
            "",
            settings.default_bar_duration,
            settings.default_bar_size,
            settings.default_bar_what_to_show,
            settings.default_bar_use_rth,
        )
    ]

    subscription_id = "CL"
    history = await service.get_historical_bars(subscription_id)
    assert history is not None
    assert len(history) == 2
    assert history[0]["open"] == pytest.approx(70.0)

    await service.shutdown()


@pytest.mark.anyio
async def test_fetch_direct_bars_can_disable_regular_trading_hours(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_DEFAULT_BAR_USE_RTH": True,
        }
    )
    fake_ib = FakeIBClient()
    mnq_contract = make_future_contract("MNQ", "CME")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: mnq_contract,
    )

    subscription = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
    )
    await service._store_passive_config(subscription)

    fake_ib.historical_data[mnq_contract] = [
        HistoricalBar(
            time=datetime(2024, 5, 21, 5, 0, tzinfo=timezone.utc),
            open=15000.0,
            high=15010.0,
            low=14990.0,
            close=15005.0,
            volume=2500,
            wap=15002.5,
            count=45,
        )
    ]

    end_time = datetime(2024, 5, 21, 6, 0, tzinfo=timezone.utc)

    result = await service.fetch_direct_bars(
        "MNQ",
        timeframe="5m",
        end=end_time,
        use_rth=False,
    )

    assert result
    assert fake_ib.get_historical_data_calls
    _, _, _, _, _, used_rth = fake_ib.get_historical_data_calls[0]
    assert used_rth is False

    await service.shutdown()


@pytest.mark.anyio
async def test_get_latest_bar_snapshot_returns_placeholder_on_no_data(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    cl_contract = make_future_contract("CL", "NYMEX")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: cl_contract,
    )

    result = await service.get_latest_bar_by_symbol(
        "CL",
        sec_type="FUT",
        exchange="NYMEX",
        currency="USD",
        ensure_snapshot=True,
    )

    assert result["status"] == "no_data"
    assert result["reason"] == "ib_no_data"
    assert result["subscription_id"] == "CL"
    assert result["symbol"] == "CL"
    assert result["timestamp"] is None

    await service.shutdown()


@pytest.mark.anyio
async def test_bootstrap_subscription_prefers_cached_bars(
    market_data_service_settings_factory, tmp_path
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    contract = make_future_contract("ES", "CME")

    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now - timedelta(seconds=40)
    cached_bars = [
        {
            "timestamp": start + timedelta(seconds=index),
            "open": 4300 + index,
            "high": 4301 + index,
            "low": 4299 + index,
            "close": 4300.5 + index,
            "volume": 100 + index,
        }
        for index in range(45)
    ]
    provider = StubHistoricalProvider(cached_bars)

    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        publisher=None,
        persistence=None,
        historical_provider=provider,
    )

    await service.startup()

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        contract=contract,
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
        bar_duration="30 S",
    )

    await service.upsert_subscription(subscription)

    assert fake_ib.get_historical_data_calls == []
    history = await service.get_historical_bars(subscription.subscription_id)
    assert history is not None
    assert len(history) == len(cached_bars)
    assert history[0]["timestamp"].startswith(start.isoformat())

    await service.shutdown()


@pytest.mark.anyio
async def test_get_latest_dom_snapshot_returns_placeholder_on_no_data(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_DEFAULT_DEPTH_ROWS": 5,
        }
    )
    fake_ib = FakeIBClient()
    es_contract = make_future_contract("ES", "CME")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: es_contract,
    )

    fetch_task = asyncio.create_task(
        service.get_latest_dom_by_symbol(
            "ES",
            sec_type="FUT",
            exchange="CME",
            ensure_snapshot=True,
            depth_rows=5,
        )
    )

    await fake_ib.wait_for_depth(es_contract)
    await fake_ib.stop_depth(es_contract)

    result = await fetch_task

    assert result["status"] == "no_data"
    assert result["reason"] == "ib_no_data"
    assert result["subscription_id"] == "ES"
    assert result["symbol"] == "ES"
    assert result["bids"] == []
    assert result["asks"] == []

    await service.shutdown()


@pytest.mark.anyio
async def test_get_latest_dom_snapshot_returns_placeholder_on_unsupported(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_AUTO_RESTART": False,
            "MARKET_DATA_DEFAULT_DEPTH_ROWS": 5,
        }
    )
    fake_ib = UnsupportedDepthIBClient(
        "Error 10089: Market depth data is not enabled for this account"
    )
    es_contract = make_future_contract("ES", "CME")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: es_contract,
    )

    result = await service.get_latest_dom_by_symbol(
        "ES",
        sec_type="FUT",
        exchange="CME",
        ensure_snapshot=True,
        depth_rows=5,
    )

    assert result["status"] == "no_data"
    assert result["reason"] == "ib_dom_unsupported"
    assert result["subscription_id"] == "ES"
    assert result["symbol"] == "ES"
    assert result["bids"] == []
    assert result["asks"] == []
    assert result["depth"] == 5

    await service.shutdown()


@pytest.mark.anyio
async def test_get_latest_ticker_snapshot_returns_placeholder_on_no_data(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_AUTO_RESTART": False}
    )
    fake_ib = FakeIBClient()
    aapl_contract = make_stock_contract("AAPL", "NASDAQ")
    service = MarketDataService(
        settings,
        ib_client_factory=lambda: fake_ib,
        contract_resolver=lambda config: aapl_contract,
    )

    fetch_task = asyncio.create_task(
        service.get_latest_ticker_by_symbol(
            "AAPL",
            sec_type="STK",
            exchange="NASDAQ",
            ensure_snapshot=True,
            snapshot=True,
        )
    )

    await fake_ib.wait_for_price(aapl_contract)
    await fake_ib.stop_price(aapl_contract)

    result = await fetch_task

    assert result["status"] == "no_data"
    assert result["reason"] == "ib_no_data"
    assert result["subscription_id"] == "AAPL"
    assert result["symbol"] == "AAPL"
    assert result["last"] is None

    await service.shutdown()


@pytest.mark.anyio
async def test_default_contract_factory_uses_service_defaults(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory()
    fake_ib = FakeIBClient()
    service = MarketDataService(settings, ib_client_factory=lambda: fake_ib)

    config = MarketDataSubscription(symbol="aapl", enable_dom=False, enable_bars=False)

    contract = service._default_contract_factory(config)

    assert isinstance(contract, Contract)
    assert contract.symbol == "AAPL"
    assert contract.secType == "STK"
    assert contract.exchange == settings.default_stock_exchange
    assert contract.currency == settings.default_stock_currency


@pytest.mark.anyio
async def test_default_contract_factory_applies_future_defaults_and_metadata(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {
            "MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME",
            "MARKET_DATA_DEFAULT_FUTURE_CURRENCY": "USD",
        }
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(settings, ib_client_factory=lambda: fake_ib)

    config = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        enable_dom=False,
        enable_bars=False,
        metadata={
            "expiry": "202412",
            "multiplier": 50,
            "trading_class": "ES",
        },
    )

    contract = service._default_contract_factory(config)

    assert isinstance(contract, Contract)
    assert contract.secType == "FUT"
    assert contract.exchange == "CME"
    assert contract.currency == "USD"
    assert contract.lastTradeDateOrContractMonth == "202412"
    assert contract.multiplier == "50"
    assert contract.tradingClass == "ES"


@pytest.mark.anyio
async def test_default_contract_factory_normalises_index_future_routing(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    fake_ib = FakeIBClient()
    service = MarketDataService(settings, ib_client_factory=lambda: fake_ib)

    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="SMART",
        enable_dom=False,
        enable_bars=False,
        metadata={
            "lastTradeDateOrContractMonth": "20251219",
        },
    )

    contract = service._default_contract_factory(config)

    assert isinstance(contract, Future)
    assert contract.exchange == "CME"
    assert getattr(contract, "primaryExchange", "") in {"", None, "SMART"}
    assert contract.lastTradeDateOrContractMonth == "20251219"


def test_default_contract_factory_keeps_CME_for_micro_index_futures(
    market_data_service_settings_factory,
) -> None:
    settings = market_data_service_settings_factory(
        {"MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME"}
    )
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=False,
        enable_bars=False,
    )

    contract = service._default_contract_factory(config)

    assert isinstance(contract, Future)
    assert contract.exchange == "CME"
    assert config.exchange == "CME"


def test_format_ib_timestamp_converts_to_utc() -> None:
    eastern = timezone(-timedelta(hours=4))
    timestamp = datetime(2024, 5, 1, 8, 30, tzinfo=eastern)

    formatted = _format_ib_timestamp(timestamp)

    assert formatted == "20240501-12:30:00"


def test_format_ib_timestamp_handles_naive_datetime() -> None:
    timestamp = datetime(2024, 5, 1, 12, 30)

    formatted = _format_ib_timestamp(timestamp)

    assert formatted == "20240501-12:30:00"


def test_is_dom_qualification_error_detects_common_markers() -> None:
    assert _is_dom_qualification_error("Error 2157: Unable to subscribe - conId missing")
    assert _is_dom_qualification_error("Failed to QUALIFY contract")
    assert not _is_dom_qualification_error("Depth stream timeout")


def test_is_dom_reset_error_detects_depth_reset() -> None:
    assert _is_dom_reset_error("Error 317: Market depth data has been reset")
    assert _is_dom_reset_error("market depth data has been reset by IB")
    assert not _is_dom_reset_error("Error 2154")


def test_is_bar_stream_reset_error_detects_historical_resets() -> None:
    assert _is_bar_stream_reset_error("Error 366: No historical data query found")
    assert _is_bar_stream_reset_error("no historical data query found for request")
    assert not _is_bar_stream_reset_error("Bar stream disconnected")
