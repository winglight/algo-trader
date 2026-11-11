from types import SimpleNamespace
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock
import asyncio

import httpx
import pytest
from ib_async import Contract, Future

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import (
    ContractQualificationServiceUnavailableError,
    MarketDataService,
    _SubscriptionHandle,
)
from ati_shared_sdk.common.broker import BrokerConnectionError


class _EmptyHistoricalClient:
    async def get_historical_data(self, *args, **kwargs):
        return []


def test_subscription_route_infers_forex_before_stock_and_crypto_defaults():
    from src.market_data.routes.subscription import _normalise_subscription_coordinates

    service = MarketDataService(MarketDataServiceSettings())
    symbol, sec_type, exchange = _normalise_subscription_coordinates(
        "USDCNH", None, None, payload_metadata={}, service=service)
    assert (symbol, sec_type, exchange) == ("USDCNH", "CASH", "IDEALPRO")
    config = MarketDataSubscription(symbol=symbol, sec_type=sec_type, exchange=exchange)
    contract = service._default_contract_factory(config)
    assert (contract.symbol, contract.secType, contract.exchange, contract.currency) == (
        "USD", "CASH", "IDEALPRO", "CNH")
    assert config.currency == "CNH"
    assert config.resolved_bar_what_to_show(service.settings) == "MIDPOINT"
    config.bar_what_to_show = "BID_ASK"
    assert config.resolved_bar_what_to_show(service.settings) == "BID_ASK"


@pytest.mark.asyncio
async def test_forex_adapter_qualification_keeps_pair_event_identity():
    client = SimpleNamespace(qualify_contract=AsyncMock(return_value={
        "symbol": "USD", "secType": "CASH", "exchange": "IDEALPRO", "currency": "CNH",
        "localSymbol": "USD.CNH", "conId": 321,
    }))
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = client
    config = MarketDataSubscription(symbol="USDCNH", enable_latest_price=True)
    await service._prepare_adapter_qualified_contract(config)
    request = client.qualify_contract.call_args.args[0]
    assert (request.symbol, request.secType, request.exchange, request.currency) == (
        "USD", "CASH", "IDEALPRO", "CNH")
    assert config.symbol == "USDCNH"
    assert config.contract.symbol == "USD"
    assert config.contract.conId == 321
    assert config.metadata["contractIdentity"]["symbol"] == "USD"


@pytest.mark.asyncio
@pytest.mark.parametrize("sec_type", ["STK", "ETF"])
async def test_alpaca_latest_price_uses_native_snapshot_not_ib_history(sec_type):
    service = MarketDataService(MarketDataServiceSettings())
    source_time = "2026-11-06T21:00:00Z"
    client = SimpleNamespace(
        get_manifest=AsyncMock(return_value={"adapter_id": "alpaca_paper", "environment": "PAPER",
            "capabilities": {"latest_price_snapshot_assets": ["STK", "ETF"]}}),
        qualify_contract=AsyncMock(return_value=Contract(symbol="TSLA", secType=sec_type, exchange="NASDAQ", currency="USD")),
        request_market_snapshot=AsyncMock(return_value={"symbol": "TSLA", "last": 359.01, "timestamp": source_time}),
        get_historical_data=AsyncMock(side_effect=AssertionError("Alpaca snapshot must not request IB 5-second bars")),
    )
    service._ib_client = client
    price = await service.get_latest_price_by_symbol("TSLA")
    assert price["price"] == 359.01
    assert price["timestamp"] == source_time
    client.request_market_snapshot.assert_awaited_once()
    client.get_historical_data.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_id", ["ccxt_crypto", "third_provider"])
async def test_latest_price_snapshot_preserves_ccxt_crypto_pair_symbol(adapter_id) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    qualified_symbols: list[str] = []
    snapshot_symbols: list[str] = []

    class _CcxtClient:
        async def get_manifest(self):
            return {
                "adapter_id": adapter_id,
                "environment": "PAPER",
                "capabilities": {"latest_price_snapshot_assets": ["CRYPTO_SPOT", "CRYPTO_PERPETUAL"]},
            }

        async def qualify_contract(self, contract):
            qualified_symbols.append(str(getattr(contract, "symbol", "")))
            qualified = Contract(
                symbol=contract.symbol,
                secType="CRYPTO_SPOT",
                exchange="OKX",
                currency="USDT",
                localSymbol="BTC-USDT",
            )
            return qualified

        async def request_market_snapshot(self, contract):
            snapshot_symbols.append(str(getattr(contract, "symbol", "")))
            return {
                "symbol": contract.symbol,
                "bid": 119999.0,
                "ask": 120001.0,
                "last": 120000.0,
                "timestamp": "2026-08-11T01:00:00Z",
            }

        async def get_historical_data(self, *args, **kwargs):
            raise AssertionError("CCXT latest price must not use IB historical bars")

    service._ib_client = _CcxtClient()
    config = MarketDataSubscription(
        symbol="BTC/USDT",
        enable_latest_price=True,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=False,
    )

    await service._prepare_latest_price_snapshot_contract(config)
    contract = await service._resolve_contract(config)
    latest = await service._fetch_latest_price_snapshot(
        config=None,
        is_active=False,
        symbol="BTC/USDT",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
    )

    assert qualified_symbols == ["BTC/USDT", "BTC/USDT"]
    assert contract.symbol == "BTC/USDT"
    assert contract.secType == "CRYPTO_SPOT"
    assert contract.exchange == "OKX"
    assert contract.currency == "USDT"
    assert contract.localSymbol == "BTC-USDT"
    assert snapshot_symbols == ["BTC/USDT"]
    assert latest["price"] == 120000.0
    assert latest["subscription_id"] == "BTC/USDT"


@pytest.mark.asyncio
async def test_latest_price_snapshot_uses_ticker_for_ccxt_perpetual_symbol() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    snapshot_contracts: list[Contract] = []

    class _CcxtClient:
        async def get_manifest(self):
            return {
                "adapter_id": "ccxt_crypto",
                "environment": "PAPER",
                "capabilities": {"latest_price_snapshot_assets": ["CRYPTO_SPOT", "CRYPTO_PERPETUAL"]},
            }

        async def qualify_contract(self, contract):
            return Contract(
                symbol=contract.symbol,
                secType="CRYPTO_PERPETUAL",
                exchange="OKX",
                currency="USDT",
                localSymbol="BTC-USDT-SWAP",
            )

        async def request_market_snapshot(self, contract):
            snapshot_contracts.append(contract)
            return {
                "symbol": contract.symbol,
                "bid": 119999.0,
                "ask": 120001.0,
                "last": 120000.0,
                "timestamp": "2026-08-11T01:00:00Z",
            }

        async def get_historical_data(self, *args, **kwargs):
            raise AssertionError("CCXT perpetual latest price must use a ticker snapshot")

    service._ib_client = _CcxtClient()

    latest = await service.get_latest_price_by_symbol("BTC/USDT:USDT")

    assert len(snapshot_contracts) == 1
    assert snapshot_contracts[0].symbol == "BTC/USDT:USDT"
    assert snapshot_contracts[0].secType == "CRYPTO_PERPETUAL"
    assert latest is not None
    assert latest["price"] == 120000.0
    assert latest["subscription_id"] == "BTC/USDT:USDT"


@pytest.mark.asyncio
async def test_latest_bar_snapshot_preserves_ccxt_crypto_pair_symbol() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    qualified_symbols: list[str] = []
    historical_requests: list[dict[str, object]] = []

    class _CcxtClient:
        async def get_manifest(self):
            return {
                "adapter_id": "ccxt_crypto",
                "environment": "PAPER",
                "capabilities": {"latest_price_snapshot_assets": ["CRYPTO_SPOT", "CRYPTO_PERPETUAL"]},
            }

        async def qualify_contract(self, contract):
            qualified_symbols.append(str(getattr(contract, "symbol", "")))
            qualified = Contract(
                symbol=contract.symbol,
                secType="CRYPTO_SPOT",
                exchange="OKX",
                currency="USDT",
                localSymbol="BTC-USDT",
            )
            qualified.conId = 1
            return qualified

        async def get_historical_data(self, contract, **kwargs):
            historical_requests.append(
                {
                    "symbol": contract.symbol,
                    "sec_type": contract.secType,
                    "exchange": contract.exchange,
                    "currency": contract.currency,
                    "local_symbol": contract.localSymbol,
                    **kwargs,
                }
            )
            return [
                SimpleNamespace(
                    time=datetime(2026, 8, 11, 1, 0, tzinfo=timezone.utc),
                    open=120000.0,
                    high=120100.0,
                    low=119900.0,
                    close=120050.0,
                    volume=1.5,
                    wap=120010.0,
                    count=42,
                )
            ]

    service._ib_client = _CcxtClient()

    latest = await service._fetch_bar_snapshot(
        config=None,
        is_active=False,
        symbol="BTC/USDT",
        timeframe="bar_5m",
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
    )

    assert qualified_symbols == ["BTC/USDT"]
    assert historical_requests == [
        {
            "symbol": "BTC/USDT",
            "sec_type": "CRYPTO_SPOT",
            "exchange": "OKX",
            "currency": "USDT",
            "local_symbol": "BTC-USDT",
            "end_datetime": "",
            "duration": "1 D",
            "bar_size": "5 mins",
            "what_to_show": "TRADES",
            "use_rth": False,
        }
    ]
    assert latest["close"] == 120050.0
    assert latest["timestamp"] == "2026-08-11T01:00:00+00:00"


@pytest.mark.asyncio
async def test_live_subscription_preserves_ccxt_crypto_pair_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MarketDataService(MarketDataServiceSettings())

    class _CcxtClient:
        async def get_manifest(self):
            return {
                "adapter_id": "ccxt_crypto",
                "environment": "PAPER",
                "capabilities": {"latest_price_snapshot_assets": ["CRYPTO_SPOT", "CRYPTO_PERPETUAL"]},
            }

        async def qualify_contract(self, contract):
            qualified = Contract(
                symbol=contract.symbol,
                secType="CRYPTO_SPOT",
                exchange="OKX",
                currency="USDT",
                localSymbol="BTC-USDT",
            )
            qualified.conId = 1
            return qualified

    service._ib_client = _CcxtClient()
    captured: dict[str, object] = {}

    async def fake_resolve_contract(config: MarketDataSubscription):
        contract = config.contract
        captured.update(
            {
                "symbol": config.symbol,
                "sec_type": config.sec_type,
                "exchange": config.exchange,
                "currency": config.currency,
                "local_symbol": config.local_symbol,
                "contract_symbol": getattr(contract, "symbol", None),
                "contract_sec_type": getattr(contract, "secType", None),
            }
        )
        return contract

    async def fake_start(self, *, start_bars: bool = True) -> None:
        return None

    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(_SubscriptionHandle, "start", fake_start)

    result = await service.upsert_subscription(
        MarketDataSubscription(
            symbol="BTC/USDT",
            sec_type="CRYPTO",
            exchange="OKX",
            enable_latest_price=True,
            enable_dom=False,
            enable_ticker=False,
            enable_bars=False,
        ),
        owner_id="ws:test",
    )

    assert result.created_new_stream is True
    assert captured == {
        "symbol": "BTC/USDT",
        "sec_type": "CRYPTO_SPOT",
        "exchange": "OKX",
        "currency": "USDT",
        "local_symbol": "BTC-USDT",
        "contract_symbol": "BTC/USDT",
        "contract_sec_type": "CRYPTO_SPOT",
    }


@pytest.mark.asyncio
async def test_historical_fetch_clears_future_local_symbol(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)

    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        local_symbol="MNQM5",
        enable_bars=False,
        enable_dom=False,
        enable_ticker=False,
        metadata={
            "localSymbol": "MNQM5",
            "lastTradeDateOrContractMonth": "20250620",
        },
    )

    async def fake_resolve_subscription(*args, **kwargs):
        return config, None

    captured: dict[str, object] = {}

    async def fake_resolve_contract(cfg):
        captured["local_symbol"] = cfg.local_symbol
        captured["metadata"] = dict(cfg.metadata or {})
        return SimpleNamespace()

    async def fake_ensure_ib_client():
        return _EmptyHistoricalClient()

    monkeypatch.setattr(service, "_resolve_subscription", fake_resolve_subscription)
    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 10, tzinfo=timezone.utc)
    await service.fetch_direct_bars("MNQ", timeframe="bar_1h", start=start, end=end)

    assert captured.get("local_symbol") is None
    metadata = captured.get("metadata", {})
    assert isinstance(metadata, dict)
    assert "localSymbol" not in metadata
    assert "lastTradeDateOrContractMonth" not in metadata
    assert "reference_date" in metadata
    assert metadata.get("include_expired") is True


@pytest.mark.asyncio
async def test_historical_fetch_uses_request_end_for_default_index_future_contract(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)

    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        local_symbol="MNQM6",
        enable_bars=False,
        enable_dom=False,
        enable_ticker=False,
        metadata={
            "localSymbol": "MNQM6",
            "lastTradeDateOrContractMonth": "20260619",
        },
    )

    async def fake_resolve_subscription(*args, **kwargs):
        return config, None

    captured: dict[str, object] = {}

    async def fake_resolve_contract(cfg):
        contract = service._default_contract_factory(cfg)
        captured.setdefault("reference_dates", []).append(cfg.metadata.get("reference_date"))
        captured["local_symbol"] = getattr(contract, "localSymbol", None)
        captured["expiry"] = getattr(contract, "lastTradeDateOrContractMonth", None)
        captured["metadata"] = dict(cfg.metadata or {})
        return contract

    async def fake_ensure_ib_client():
        return _EmptyHistoricalClient()

    monkeypatch.setattr(service, "_resolve_subscription", fake_resolve_subscription)
    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    start = datetime(2026, 6, 10, tzinfo=timezone.utc)
    end = datetime(2026, 6, 16, tzinfo=timezone.utc)
    await service.fetch_direct_bars("MNQ", timeframe="bar_1h", start=start, end=end)

    assert captured["local_symbol"] == "MNQU6"
    assert captured["expiry"] == "20260918"
    assert captured["reference_dates"] == ["2026-06-16T00:00:00+00:00"]
    metadata = captured.get("metadata", {})
    assert isinstance(metadata, dict)
    assert "localSymbol" not in metadata
    assert "lastTradeDateOrContractMonth" not in metadata
    assert metadata.get("include_expired") is True


@pytest.mark.asyncio
async def test_historical_fetch_resolves_default_index_future_per_chunk(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        local_symbol="MNQZ6",
        enable_bars=False,
        enable_dom=False,
        enable_ticker=False,
        metadata={"localSymbol": "MNQZ6", "lastTradeDateOrContractMonth": "20261218"},
    )

    async def fake_resolve_subscription(*args, **kwargs):
        return config, None

    reference_dates: list[str] = []

    async def fake_resolve_contract(cfg):
        reference_dates.append(str(cfg.metadata.get("reference_date")))
        return SimpleNamespace()

    async def fake_ensure_ib_client():
        return _EmptyHistoricalClient()

    monkeypatch.setattr(service, "_resolve_subscription", fake_resolve_subscription)
    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    await service.fetch_direct_bars(
        "MNQ",
        timeframe="bar_1h",
        start=datetime(2026, 1, 1, tzinfo=timezone.utc),
        end=datetime(2026, 7, 1, tzinfo=timezone.utc),
    )

    assert len(reference_dates) > 1
    assert len(set(reference_dates)) > 1
    assert reference_dates[-1] == "2026-07-01T00:00:00+00:00"


@pytest.mark.asyncio
async def test_resolve_contract_ignores_stale_qualified_index_future_contract(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)

    stale_contract = Future("MNQ", "20260619", "CME", localSymbol="MNQM6")
    stale_contract.conId = 750150193
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        local_symbol=None,
        contract=stale_contract,
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
        metadata={
            "localSymbol": "MNQM6",
            "lastTradeDateOrContractMonth": "20260619",
            "reference_date": "2026-06-15T04:00:00+00:00",
        },
    )

    captured: dict[str, object] = {}

    class _Client:
        async def qualify_contract(self, contract):
            captured["local_symbol"] = getattr(contract, "localSymbol", None)
            captured["expiry"] = getattr(contract, "lastTradeDateOrContractMonth", None)
            contract.conId = 770561201
            return contract

    async def fake_ensure_ib_client():
        return _Client()

    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    contract = await service._resolve_contract(config)

    assert captured["local_symbol"] == "MNQU6"
    assert captured["expiry"] == "20260918"
    assert getattr(contract, "conId", None) == 770561201
    assert config.local_symbol == "MNQU6"


@pytest.mark.asyncio
async def test_resolve_contract_stops_after_broker_runner_unavailable(monkeypatch):
    settings = MarketDataServiceSettings(allow_degraded_mode=True)
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
    )
    calls: list[object] = []

    class _Client:
        async def qualify_contract(self, contract):
            calls.append(contract)
            raise httpx.ConnectError("[Errno -2] Name or service not known")

    async def fake_ensure_ib_client():
        return _Client()

    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    with pytest.raises(
        ContractQualificationServiceUnavailableError,
        match="broker runner unavailable",
    ):
        await service._resolve_contract(config)

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_unavailable_qualification_never_waits_for_recovery_or_substitutes_unqualified_data(monkeypatch):
    service=MarketDataService(MarketDataServiceSettings(allow_degraded_mode=True))
    client=SimpleNamespace(qualify_contract=AsyncMock(side_effect=httpx.ConnectError('broker runner unavailable')),
        get_manifest=AsyncMock(return_value={"adapter_id": "ibkr_paper"}))
    monkeypatch.setattr(service,'_ensure_ib_client',AsyncMock(return_value=client))
    started,release=asyncio.Event(),asyncio.Event()
    async def recovery(**kwargs):
        started.set()
        await release.wait()
        raise RuntimeError('Synthetic recovery failure must not change the original request error')
    recover=AsyncMock(side_effect=recovery)
    monkeypatch.setattr(service,'_request_broker_runner_restart',recover)
    for symbol in ('MNQ','MES'):
        config=MarketDataSubscription(symbol=symbol,sec_type='FUT',exchange='CME',enable_bars=True,enable_dom=False,enable_ticker=False,bar_timeframe='bar_5m')
        with pytest.raises(ContractQualificationServiceUnavailableError,match='broker runner unavailable'):
            await asyncio.wait_for(service._resolve_contract(config),timeout=0.5)
        assert config.contract is None
    await asyncio.wait_for(started.wait(),timeout=0.5)
    recover.assert_awaited_once()
    release.set()
    await service._qualification_recovery_task


@pytest.mark.asyncio
async def test_resolve_contract_reports_broker_runner_unavailable_before_qualification(monkeypatch):
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
    )

    async def unavailable_client():
        raise BrokerConnectionError("Broker runner is unavailable")

    async def no_restart(**_kwargs):
        return False

    monkeypatch.setattr(service, "_ensure_ib_client", unavailable_client)
    monkeypatch.setattr(service, "_request_broker_runner_restart", no_restart)

    with pytest.raises(
        ContractQualificationServiceUnavailableError,
        match="broker runner unavailable",
    ):
        await service._resolve_contract(config)


@pytest.mark.asyncio
async def test_dom_snapshot_uses_redis_cache_instead_of_disk(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)
    config = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="SMART",
        enable_bars=False,
        enable_dom=True,
        enable_ticker=False,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=None)

    payload = {"symbol": "AAPL", "timestamp": "2026-03-10T00:00:00+00:00"}
    metrics = {"symbol": "AAPL", "timestamp": "2026-03-10T00:00:00+00:00", "obi": 0.3}

    monkeypatch.setattr(service, "_serialize_dom_snapshot", lambda *_: payload)
    monkeypatch.setattr(service, "_compute_dom_metrics", lambda *_: metrics)
    append_dom = AsyncMock()
    append_metrics = AsyncMock()
    publish = AsyncMock()
    mark_push = AsyncMock()
    persist_dom = AsyncMock(side_effect=AssertionError("should not persist dom to disk"))
    persist_metrics = AsyncMock(
        side_effect=AssertionError("should not persist dom metrics to disk")
    )
    monkeypatch.setattr(service, "_append_dom_snapshot_to_redis", append_dom)
    monkeypatch.setattr(service, "_append_dom_metrics_to_redis", append_metrics)
    monkeypatch.setattr(service, "_publish", publish)
    monkeypatch.setattr(service, "_mark_stream_push", mark_push)
    monkeypatch.setattr(service, "_persist_dom", persist_dom)
    monkeypatch.setattr(service, "_persist_dom_metrics", persist_metrics)

    await service._handle_dom_snapshot(handle, snapshot=SimpleNamespace())

    append_dom.assert_awaited_once_with(handle, payload)
    append_metrics.assert_awaited_once_with(handle, metrics)
    publish.assert_awaited_once()
    mark_push.assert_awaited_once_with(config.subscription_id, "dom")
    persist_dom.assert_not_awaited()
    persist_metrics.assert_not_awaited()


def test_market_data_redis_cache_ttl_defaults_to_seven_days():
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)
    assert settings.redis_cache_ttl_seconds == 604800
    assert settings.redis_bar_cache_max_records == 50000
    assert settings.redis_dom_snapshot_window == 1
    assert settings.redis_dom_metrics_window == 100
    assert service._redis_cache_ttl("bar_5m") == 604800
    assert service._redis_cache_ttl("bar_1w") == 1814400

    low_ttl_service = MarketDataService(replace(settings, redis_cache_ttl_seconds=60))
    assert low_ttl_service._redis_cache_ttl("bar_1m") == 604800


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_phase", ["prepare", "resolve"])
async def test_subscription_broker_discovery_has_a_bounded_retryable_failure(monkeypatch, blocked_phase):
    import asyncio
    from src.market_data import service as service_module

    service = MarketDataService(MarketDataServiceSettings())
    cancelled = asyncio.Event()

    async def blocked(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(service_module, "_bounded_timeout", lambda *args, **kwargs: 0.01)
    monkeypatch.setattr(service, "_prepare_adapter_qualified_contract", blocked if blocked_phase == "prepare" else AsyncMock())
    monkeypatch.setattr(service, "_resolve_contract", blocked if blocked_phase == "resolve" else AsyncMock())
    config = MarketDataSubscription(symbol="MNQ", enable_bars=True, bar_timeframe="bar_5m", enable_dom=False, enable_ticker=False)
    with pytest.raises(ContractQualificationServiceUnavailableError, match="timed out"):
        await asyncio.wait_for(service.upsert_subscription(config, owner_id="strategy-spec:8"), timeout=0.2)
    assert cancelled.is_set()
    assert not service._subscriptions
