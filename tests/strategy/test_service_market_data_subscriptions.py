import asyncio
import logging
from datetime import datetime, timezone
from types import MethodType, SimpleNamespace

import pytest

from src.common.market_data.bootstrap import (
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
from src.market_data.config import (
    MarketDataSubscription,
    load_market_data_example_defaults,
    load_market_data_settings,
)
from src.market_data.service import MarketDataService
from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings
from src.strategy.base import BaseStrategy
from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import (
    StrategyMarketDataCoordinator,
    StrategyServiceResources,
    StrategySubscriptionDemand,
)
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategies.candle import CandleSubscriptionStrategy
from src.strategies.dom import DOMSubscriptionStrategy
from src.server.market_data import MarketDataServiceClient


class DummyStrategy(BaseStrategy):
    symbol: str = "ES"
    interval: str = "1m"


class RecordingBootstrapper:
    def __init__(self) -> None:
        self.ensured: list[
            tuple[
                str,
                str,
                str | None,
                dict[str, float | None],
                frozenset[str],
                dict[str, str],
                dict[str, str],
            ]
        ] = []
        self.released: list[
            tuple[str, str, str | None, frozenset[str], dict[str, str]]
        ] = []
        self._ids: dict[tuple[str, str | None], str] = {}

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,  # type: ignore[override]
        *,
        source,
        streams,
        metadata=None,
        channels=None,
    ) -> SubscriptionEnsureResult:
        stream_set = frozenset(streams)
        payload = (
            owner_id,
            symbol,
            timeframe,
            dict(throttles),
            stream_set,
            dict(metadata or {}),
            dict(channels or {}),
        )
        self.ensured.append(payload)
        subscription_id = f"{symbol}:{timeframe or 'none'}"
        self._ids[(symbol, timeframe)] = subscription_id
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
            enabled_streams=stream_set,
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source,
        streams=None,
        throttles=None,
        channels=None,
        metadata=None,
    ) -> SubscriptionReleaseResult:
        stream_set = frozenset(streams or [])
        self.released.append(
            (owner_id, symbol, timeframe, stream_set, dict(channels or {}))
        )
        subscription_id = self._ids.get((symbol, timeframe)) or f"{symbol}:{timeframe or 'none'}"
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
            enabled_streams=stream_set,
        )


class RecordingChannel:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, payload: dict[str, object]) -> None:
        self.messages.append((channel, payload))


class FlakyHealthFacade:
    def __init__(self) -> None:
        self.calls = 0

    async def ensure_stream_active(self, strategy_id: str, stream: str) -> bool:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("health check failed")
        return True


class DummyDomService:
    def is_running(self) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def start_symbol(self, config) -> None:  # pragma: no cover - helper
        return None

    def stop_symbol(self, symbol: str) -> None:  # pragma: no cover - helper
        return None


class _StaticMarketDataClient(MarketDataServiceClient):
    def __init__(self, configs: list[SimpleNamespace]) -> None:
        super().__init__("http://example.com")
        self._configs = list(configs)

    async def list_subscriptions(self) -> list[SimpleNamespace]:
        return list(self._configs)


@pytest.mark.anyio(backend="asyncio")
async def test_strategy_resources_coordinate_market_data(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    helper = RecordingBootstrapper()
    settings = strategy_settings_factory({})
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.market_data_throttles = {"dom": 0.1, "ticker": 0.2}
    resources.set_market_data_dependencies(bootstrapper=helper)

    runner = resources.create_runner()
    initial_listener_count = len(getattr(runner, "_on_started", ()))
    assert initial_listener_count > 0
    resources.attach_market_data_handlers(runner)
    assert len(getattr(runner, "_on_started", ())) == initial_listener_count

    alpha = DummyStrategy(name="alpha")
    beta = DummyStrategy(name="beta")
    beta.symbol = "ES"

    resources.manager.register(alpha, auto_start=False)
    resources.manager.register(beta, auto_start=False)
    resources._strategy_configs["alpha"] = StrategyConfigModel(
        strategy_id="alpha",
        strategy_type="dom_structure",
        title="Alpha",
        primary_symbol="ES",
        strategy_origin="external",
    )
    resources._strategy_configs["beta"] = StrategyConfigModel(
        strategy_id="beta",
        strategy_type="dom_structure",
        title="Beta",
        primary_symbol="ES",
        strategy_origin="internal",
    )

    assert await resources.seed_market_data_subscriptions() is True
    assert helper.ensured, "expected market data subscription to be seeded"
    owner_id, symbol, timeframe, throttles, streams, metadata, channels = helper.ensured[-1]
    assert owner_id == "strategy-service"
    assert symbol == "ES"
    assert timeframe == "bar_1m"
    assert streams == frozenset({"bar"})

    ensure_count = len(helper.ensured)
    await runner._dispatch_started(alpha)
    await runner._dispatch_started(beta)
    assert len(helper.ensured) == ensure_count

    await runner._dispatch_stopped(alpha)
    assert helper.released[-1] == (
        "strategy-service",
        "ES",
        "bar_1m",
        frozenset({"bar"}),
        {},
    )

    await runner._dispatch_stopped(beta)
    assert helper.released[-1] == (
        "strategy-service",
        "ES",
        "bar_1m",
        frozenset(),
        {},
    )


@pytest.mark.anyio(backend="asyncio")
async def test_schedule_snapshot_from_secondary_event_loop(caplog) -> None:
    resources = StrategyServiceResources()
    coordinator = StrategyMarketDataCoordinator(
        RecordingBootstrapper(), owner_id="strategy-service", throttles={}
    )
    resources.subscription_coordinator = coordinator

    snapshot_called = asyncio.Event()
    original_snapshot_state = coordinator.snapshot_state

    async def _wrapped_snapshot_state(self: StrategyMarketDataCoordinator):
        try:
            return await original_snapshot_state()
        finally:
            snapshot_called.set()

    coordinator.snapshot_state = MethodType(
        _wrapped_snapshot_state, coordinator
    )

    resources._capture_market_data_event_loop()

    async def _invoke_from_secondary_loop() -> None:
        loop = asyncio.get_running_loop()

        def _runner() -> None:
            secondary_loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(secondary_loop)

                def _call() -> None:
                    try:
                        resources._schedule_market_data_snapshot_publish()
                    finally:
                        secondary_loop.stop()

                secondary_loop.call_soon(_call)
                secondary_loop.run_forever()
            finally:
                asyncio.set_event_loop(None)
                secondary_loop.close()

        await loop.run_in_executor(None, _runner)

    with caplog.at_level(logging.ERROR):
        await _invoke_from_secondary_loop()
        await asyncio.wait_for(snapshot_called.wait(), timeout=1.0)

    assert all(
        "is bound to a different event loop" not in message
        for message in caplog.messages
    )


@pytest.mark.anyio(backend="asyncio")
async def test_combined_bar_subscriber_rendered_in_snapshot() -> None:
    bootstrapper = RecordingBootstrapper()
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper, owner_id="strategy-service", throttles={"bar": 1.0}
    )

    demand = StrategySubscriptionDemand(
        symbol="ES",
        timeframe="1m",
        streams=frozenset({"bar"}),
        channels={},
    )
    await coordinator.ensure("alpha", demand, metadata={"strategy_id": "alpha"})

    combined_subscriber = {
        "owner_id": "strategy-service",
        "source": "strategy-service",
        "stream": "bar",
        "strategy_id": "omega",
    }
    config = SimpleNamespace(
        subscription_id="sub-1",
        symbol="ES",
        timeframe=None,
        dom_subscribers=[],
        ticker_subscribers=[],
        bar_subscribers=[],
        subscribers=[combined_subscriber],
        metadata={"bar_timeframe": "bar_1m"},
        symbol_state={"symbol": "ES"},
    )
    client = _StaticMarketDataClient([config])
    coordinator._reconciliation_client = client

    await coordinator.reconcile_now()

    snapshot = await coordinator.snapshot_state()
    subscriptions = snapshot.get("subscriptions", [])
    assert subscriptions, "expected subscription snapshot entries"
    entry = subscriptions[0]
    bar_subscribers = entry.get("bar_subscribers", [])
    assert any(sub.get("strategy_id") == "omega" for sub in bar_subscribers)


@pytest.mark.anyio(backend="asyncio")
async def test_combined_bar_subscriber_marks_bar_stream_active() -> None:
    bootstrapper = RecordingBootstrapper()
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper, owner_id="strategy-service", throttles={"bar": 1.0, "dom": 0.5}
    )

    demand = StrategySubscriptionDemand(
        symbol="ES",
        timeframe=None,
        streams=frozenset({"dom", "bar"}),
        channels={},
    )
    await coordinator.ensure("alpha", demand, metadata={"strategy_id": "alpha"})

    combined_subscriber = {
        "owner_id": "strategy-service",
        "source": "strategy-service",
        "stream": "bar",
    }
    dom_subscriber = {
        "owner_id": "strategy-service",
        "source": "strategy-service",
        "stream": "dom",
    }
    config = SimpleNamespace(
        subscription_id="sub-1",
        symbol="ES",
        timeframe=None,
        dom_subscribers=[dom_subscriber],
        ticker_subscribers=[],
        bar_subscribers=[],
        subscribers=[combined_subscriber],
        metadata={"bar_timeframe": "bar_1m"},
        symbol_state={"symbol": "ES"},
    )
    client = _StaticMarketDataClient([config])
    coordinator._reconciliation_client = client

    await coordinator.reconcile_now()

    assert await coordinator.ensure_stream_active("alpha", "bar") is True
    health = await coordinator.get_subscription_health("alpha")
    assert health["missing_streams"] == []


@pytest.mark.anyio(backend="asyncio")
async def test_candle_health_check_does_not_log_missing_bar_when_active() -> None:
    bootstrapper = RecordingBootstrapper()
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper, owner_id="strategy-service", throttles={"bar": 1.0, "dom": 0.5}
    )

    demand = StrategySubscriptionDemand(
        symbol="ES",
        timeframe=None,
        streams=frozenset({"dom", "bar"}),
        channels={},
    )
    await coordinator.ensure(
        "candle-health",
        demand,
        metadata={"strategy_id": "candle-health"},
    )

    strategy = CandleSubscriptionStrategy(name="candle-health", symbol="ES", interval="1m")
    telemetry = DomRuntimeTelemetryService(stale_after=10, max_logs=10)
    strategy.runtime_telemetry = telemetry
    strategy.market_data_subscription_health = coordinator
    strategy._telemetry_start_session()

    combined_subscriber = {
        "owner_id": "strategy-service",
        "source": "strategy-service",
        "stream": "bar",
    }
    dom_subscriber = {
        "owner_id": "strategy-service",
        "source": "strategy-service",
        "stream": "dom",
    }
    config = SimpleNamespace(
        subscription_id="sub-2",
        symbol="ES",
        timeframe=None,
        dom_subscribers=[dom_subscriber],
        ticker_subscribers=[],
        bar_subscribers=[],
        subscribers=[combined_subscriber],
        metadata={"bar_timeframe": "bar_1m"},
        symbol_state={"symbol": "ES"},
    )
    client = _StaticMarketDataClient([config])
    coordinator._reconciliation_client = client

    await coordinator.reconcile_now()
    await strategy._check_bar_stream_health()

    snapshot = telemetry.snapshot(strategy._telemetry_strategy_id())
    waiting_logs = [
        entry
        for entry in snapshot.get("logs", [])
        if entry.get("message") == "Unified bar stream inactive; awaiting coordinator refresh"
    ]
    assert waiting_logs == []


@pytest.mark.anyio(backend="asyncio")
async def test_create_runner_attaches_unified_market_data_handlers(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")

    helper = RecordingBootstrapper()
    settings = strategy_settings_factory({})
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.market_data_throttles = {"dom": 0.05}
    resources.set_market_data_dependencies(bootstrapper=helper)

    runner = resources.create_runner()

    gamma = DummyStrategy(name="gamma")
    resources.manager.register(gamma, auto_start=False)
    resources._strategy_configs["gamma"] = StrategyConfigModel(
        strategy_id="gamma",
        strategy_type="dom_structure",
        title="Gamma",
        primary_symbol="ES",
        strategy_origin="external",
    )

    assert helper.ensured == []

    await runner._dispatch_started(gamma)

    assert helper.ensured, "expected market data subscription to be ensured on start"
    owner_id, symbol, timeframe, _, streams, _, channels = helper.ensured[-1]
    assert owner_id == "strategy-service"
    assert symbol == "ES"
    assert timeframe == "bar_1m"
    assert streams == frozenset({"bar"})


@pytest.mark.anyio(backend="asyncio")
async def test_strategy_resources_infer_futures_metadata(strategy_settings_factory) -> None:
    helper = RecordingBootstrapper()
    settings = strategy_settings_factory({})
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.market_data_throttles = {"dom": 0.25}
    resources.set_market_data_dependencies(bootstrapper=helper)

    resources._strategy_configs["futures"] = StrategyConfigModel(
        strategy_id="futures",
        strategy_type="dom_structure",
        title="Futures Strategy",
        primary_symbol="ES",
        parameters={
            "sec_type": "FUT",
            "exchange": "CME",
            "tradingClass": "ES",
            "localSymbol": "ESM4",
            "multiplier": "50",
            "lastTradeDateOrContractMonth": "202406",
        },
    )

    coordinator = resources.subscription_coordinator
    assert coordinator is not None

    metadata = resources._strategy_metadata_payload("futures")
    ensured = await coordinator.ensure(
        "futures",
        StrategySubscriptionDemand(
            symbol="ES", timeframe="1s", streams=frozenset({"bar"})
        ),
        metadata=metadata,
    )
    assert ensured.success is True
    assert helper.ensured, "expected futures subscription to be requested"

    _, symbol, timeframe, _, streams, payload, channels = helper.ensured[-1]
    assert symbol == "ES"
    assert timeframe == "bar_1s"
    assert streams == frozenset({"bar"})
    assert channels == {}
    assert payload == {}

    assert metadata.get("sec_type") == "FUT"
    assert metadata.get("exchange") == "CME"
    assert metadata.get("tradingClass") == "ES"
    assert str(metadata.get("localSymbol", "")).startswith("ES")
    assert metadata.get("multiplier") == "50"

    expiry = metadata.get("lastTradeDateOrContractMonth")
    assert isinstance(expiry, str) and expiry.isdigit() and len(expiry) in {6, 8}

    contract_month = metadata.get("contractMonth")
    if contract_month is not None:
        assert isinstance(contract_month, str) and contract_month.isdigit()

    env = load_market_data_example_defaults()
    md_settings = load_market_data_settings(env)
    service = MarketDataService(md_settings)
    subscription = MarketDataSubscription(
        symbol=symbol,
        sec_type="FUT",
        exchange=metadata.get("exchange"),
        enable_dom=False,
        enable_bars=False,
        metadata=metadata,
    )

    contract = service._default_contract_factory(subscription)

    assert contract.secType == "FUT"
    assert contract.tradingClass == "ES"
    assert contract.lastTradeDateOrContractMonth


@pytest.mark.anyio(backend="asyncio")
async def test_candle_strategy_requests_bar_stream(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    monkeypatch.setenv("MARKET_DATA_REDIS_BAR_CHANNEL", "market.bar")
    helper = RecordingBootstrapper()
    settings = strategy_settings_factory(
        {"MARKET_DATA_REDIS_BAR_CHANNEL": "market.bar"}
    )
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.market_data_throttles = {"bar": 0.25, "dom": 0.1}
    resources.set_market_data_dependencies(bootstrapper=helper)

    runner = resources.create_runner()
    resources.attach_market_data_handlers(runner)

    candle = CandleSubscriptionStrategy(name="candle", symbol="ES", interval="1m")
    resources.manager.register(candle, auto_start=False)
    resources._strategy_configs["candle"] = StrategyConfigModel(
        strategy_id="candle",
        strategy_type="candle_strategy",
        title="Candle",
        primary_symbol="ES",
        strategy_origin="internal",
    )

    await runner._dispatch_started(candle)

    assert helper.ensured, "expected candle strategy to request market data"
    _, symbol, timeframe, _, streams, _, channels = helper.ensured[-1]
    assert symbol == "ES"
    assert timeframe == "bar_1m"
    assert streams == frozenset({"bar"})
    assert channels.get("bar") == "market.bar-ES"


@pytest.mark.anyio(backend="asyncio")
async def test_dom_strategy_requests_dom_stream(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    helper = RecordingBootstrapper()
    settings = strategy_settings_factory({})
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.market_data_throttles = {"bar": 0.2, "dom": 0.05}
    resources.set_market_data_dependencies(bootstrapper=helper)

    runner = resources.create_runner()
    resources.attach_market_data_handlers(runner)

    dom_strategy = DOMSubscriptionStrategy(name="dom", symbol="ES")
    dom_strategy.timeframe = "1m"
    resources.manager.register(dom_strategy, auto_start=False)
    resources._strategy_configs["dom"] = StrategyConfigModel(
        strategy_id="dom",
        strategy_type="dom_strategy",
        title="DOM",
        primary_symbol="ES",
        strategy_origin="external",
    )

    await runner._dispatch_started(dom_strategy)

    assert helper.ensured, "expected dom strategy to request market data"
    _, symbol, timeframe, _, streams, _, channels = helper.ensured[-1]
    assert symbol == "ES"
    assert timeframe == "bar_1m"
    assert streams == frozenset({"dom"})
    assert channels.get("dom") == "market.dom-ES"


@pytest.mark.anyio(backend="asyncio")
async def test_dom_health_check_task_runs_periodically() -> None:
    facade = FlakyHealthFacade()
    strategy = DOMSubscriptionStrategy(
        name="dom-health", symbol="ES", dom_stream_health_check_interval=0.01
    )
    strategy.set_dependencies(
        market_data_subscription_health=facade, dom_service=DummyDomService()
    )

    started = strategy.start()
    assert started is True
    strategy._dom_stream_refresh_inflight = True

    await strategy.on_start()
    await asyncio.sleep(0.05)

    assert facade.calls >= 2
    assert strategy._dom_stream_refresh_inflight is False

    strategy.stop()
    await strategy.on_stop()
    task = getattr(strategy, "_dom_stream_health_check_task", None)
    assert task is None or task.done()


@pytest.mark.anyio(backend="asyncio")
async def test_mixed_strategies_downgrade_streams_on_stop(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    helper = RecordingBootstrapper()
    settings = strategy_settings_factory({})
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.market_data_throttles = {"bar": 0.1, "dom": 0.05}
    resources.set_market_data_dependencies(bootstrapper=helper)

    runner = resources.create_runner()
    resources.attach_market_data_handlers(runner)

    candle = CandleSubscriptionStrategy(name="candle-mix", symbol="ES", interval="1m")
    dom_strategy = DOMSubscriptionStrategy(name="dom-mix", symbol="ES")
    dom_strategy.timeframe = "1m"

    resources.manager.register(candle, auto_start=False)
    resources.manager.register(dom_strategy, auto_start=False)
    resources._strategy_configs["candle-mix"] = StrategyConfigModel(
        strategy_id="candle-mix",
        strategy_type="candle_strategy",
        title="CandleMix",
        primary_symbol="ES",
        strategy_origin="internal",
    )
    resources._strategy_configs["dom-mix"] = StrategyConfigModel(
        strategy_id="dom-mix",
        strategy_type="dom_strategy",
        title="DOMMix",
        primary_symbol="ES",
        strategy_origin="external",
    )

    await runner._dispatch_started(candle)
    await runner._dispatch_started(dom_strategy)

    assert len(helper.ensured) >= 2
    _, _, _, _, candle_streams, _, candle_channels = helper.ensured[-2]
    _, _, _, _, union_streams, _, union_channels = helper.ensured[-1]
    assert candle_streams == frozenset({"bar"})
    assert union_streams == frozenset({"bar", "dom"})
    assert candle_channels.get("bar") == "market.bar-ES"
    assert union_channels.get("bar") == "market.bar-ES"
    assert union_channels.get("dom") == "market.dom-ES"

    await runner._dispatch_stopped(candle)
    assert helper.released[-1] == (
        "strategy-service",
        "ES",
        "bar_1m",
        frozenset({"dom"}),
        {"dom": "market.dom-ES"},
    )

    await runner._dispatch_stopped(dom_strategy)
    assert helper.released[-1] == (
        "strategy-service",
        "ES",
        "bar_1m",
        frozenset(),
        {},
    )


@pytest.mark.anyio(backend="asyncio")
async def test_initialise_creates_unified_market_data_bootstrapper(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")

    created: dict[str, object] = {}

    class AutoRecordingBootstrapper:
        def __init__(
            self,
            base_url: str,
            *,
            timeout: object | None = None,
            base_url_resolver=None,
        ) -> None:
            created["base_url"] = base_url
            created["timeout"] = timeout
            created["resolver"] = base_url_resolver
            self.ensure_calls: list[
                tuple[
                    str,
                    str,
                    str | None,
                    dict[str, float | None],
                    frozenset[str],
                    dict[str, str],
                    dict[str, str],
                ]
            ] = []

        async def ensure_subscription(
            self,
            owner_id: str,
            symbol: str,
            timeframe: str | None,
            throttles,
            *,
            source,
            streams,
            metadata=None,
            channels=None,
        ) -> SubscriptionEnsureResult:
            self.ensure_calls.append(
                (
                    owner_id,
                    symbol,
                    timeframe,
                    dict(throttles),
                    frozenset(streams),
                    dict(metadata or {}),
                    dict(channels or {}),
                )
            )
            return SubscriptionEnsureResult(
                success=True,
                subscription_id="auto",
                attempts=1,
                enabled_streams=frozenset(streams),
            )

        async def release_subscription(
            self,
            owner_id: str,
            symbol: str,
            timeframe: str | None,
            *,
            source,
            streams=None,
            throttles=None,
            channels=None,
        ) -> SubscriptionReleaseResult:
            return SubscriptionReleaseResult(
                success=True,
                subscription_id="auto",
                attempts=1,
                enabled_streams=frozenset(streams or []),
            )

    monkeypatch.setattr(
        "src.strategy.resources.MarketDataSubscriptionBootstrapper",
        AutoRecordingBootstrapper,
    )

    class _StubRedisClient:
        async def ping(self) -> bool:
            return True

        async def close(self) -> None:
            return None

    redis_manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: _StubRedisClient()
    )
    resources = StrategyServiceResources(redis_manager=redis_manager)

    class _StubEndpoint:
        def __init__(self, url: str) -> None:
            self._url = url

        def current(self) -> str:
            return self._url

        async def resolve(self) -> str:
            return self._url

    endpoint = _StubEndpoint("http://resolved.market")
    resources.shared_dependencies["market_data_service_endpoint"] = endpoint

    settings = strategy_settings_factory(
        {
            "market_data_rest_base_url": "http://configured.local",
            "market_data_rest_timeout": 12.5,
        }
    )

    resources.initialise(settings)

    bootstrapper = resources.market_data_bootstrapper
    assert isinstance(bootstrapper, AutoRecordingBootstrapper)
    assert created["base_url"] == "http://resolved.market"
    assert created["timeout"] == 12.5
    resolver = created.get("resolver")
    assert callable(resolver)
    assert getattr(resolver, "__self__", None) is endpoint
    assert resources.shared_dependencies["market_data_bootstrapper"] is bootstrapper

    coordinator = resources.subscription_coordinator
    assert coordinator is not None

    ensured = await coordinator.ensure(
        "alpha",
        StrategySubscriptionDemand(symbol="ES", timeframe="1m", streams=frozenset({"bar"})),
    )
    assert ensured.success is True

    assert bootstrapper.ensure_calls, "expected ensure_subscription to be invoked"
    (
        owner_id,
        symbol,
        timeframe,
        throttles,
        streams,
        metadata,
        channels,
    ) = bootstrapper.ensure_calls[0]
    assert owner_id == "strategy-service"
    assert symbol == "ES"
    assert timeframe == "bar_1m"
    assert streams == frozenset({"bar"})
    assert "dom" in throttles and "bar" in throttles
    assert metadata == {}
    assert channels == {}


@pytest.mark.anyio(backend="asyncio")
async def test_refresh_dom_stream_logs_coordinator_failure() -> None:
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    resources = StrategyServiceResources()
    resources.runtime_telemetry = telemetry
    resources.market_data_throttles = {"dom": 0.05}

    class _Coordinator:
        async def ensure(self, *args, **kwargs):
            return StrategyMarketDataCoordinator.EnsureOutcome(
                success=False,
                cause_code="market_data/unavailable",
                message="service down",
            )

    class _DomService:
        async def refresh_symbol(self, symbol: str) -> bool:
            return True

    resources.subscription_coordinator = _Coordinator()
    resources.dom_service = _DomService()

    strategy = DOMSubscriptionStrategy(name="LogFailure", symbol="ES")
    strategy.identifier = 801
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    original_log = strategy._telemetry_log

    def _capture(self, message: str, **kwargs):
        return original_log(message, **kwargs)

    strategy._telemetry_log = MethodType(_capture, strategy)

    result = await resources.refresh_dom_stream(strategy, reason="manual testing")
    assert result is False

    session = telemetry._sessions[strategy.identifier]
    failure_entries = [
        entry
        for entry in session.iter_logs()
        if entry.message == "Market data coordinator failed to ensure DOM stream"
    ]
    assert failure_entries, "expected coordinator failure log entry"
    details = failure_entries[-1].details or {}
    assert details["cause_code"] == "market_data/unavailable"
    assert details["cause_category"] == "market_data"
    assert details["failure_reason"] == "service down"
    assert details["refresh_reason"] == "manual testing"
    assert session.status_cause_code == "warning"


@pytest.mark.anyio(backend="asyncio")
async def test_refresh_dom_stream_logs_dom_service_failure() -> None:
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    resources = StrategyServiceResources()
    resources.runtime_telemetry = telemetry

    class _Coordinator:
        async def ensure(self, *args, **kwargs):
            return StrategyMarketDataCoordinator.EnsureOutcome(success=True)

    class _DomService:
        def __init__(self) -> None:
            self._bootstrapper = object()

        async def refresh_symbol(self, symbol: str) -> bool:
            raise RuntimeError("dom refresh failed")

    resources.subscription_coordinator = _Coordinator()
    resources.dom_service = _DomService()

    strategy = DOMSubscriptionStrategy(name="LogDomFailure", symbol="ES")
    strategy.identifier = 802
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    result = await resources.refresh_dom_stream(strategy, reason="scheduled check")
    assert result is False

    session = telemetry._sessions[strategy.identifier]
    service_entries = [
        entry
        for entry in session.iter_logs()
        if entry.message == "DOM service refresh failed"
    ]
    assert service_entries, "expected DOM service failure log entry"
    failure_details = service_entries[-1].details or {}
    assert failure_details["cause_code"] == "strategy/dom_refresh_error"
    assert failure_details["cause_category"] == "strategy"
    assert failure_details["failure_reason"] == "dom refresh failed"
    assert failure_details["refresh_reason"] == "scheduled check"
    incomplete_entries = [
        entry
        for entry in session.iter_logs()
        if entry.message == "DOM stream refresh incomplete"
    ]
    assert incomplete_entries, "expected refresh incomplete log entry"
    incomplete_details = incomplete_entries[-1].details or {}
    assert incomplete_details["cause_code"] == "dom/refresh_incomplete"
    assert incomplete_details["cause_category"] == "strategy"
    assert incomplete_details["refresh_reason"] == "scheduled check"


@pytest.mark.anyio(backend="asyncio")
async def test_refresh_dom_stream_logs_success() -> None:
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    resources = StrategyServiceResources()
    resources.runtime_telemetry = telemetry

    class _Coordinator:
        async def ensure(self, *args, **kwargs):
            return StrategyMarketDataCoordinator.EnsureOutcome(success=True)

    class _DomService:
        def __init__(self) -> None:
            self._bootstrapper = object()

        async def refresh_symbol(self, symbol: str) -> bool:
            return True

    resources.subscription_coordinator = _Coordinator()
    resources.dom_service = _DomService()

    strategy = DOMSubscriptionStrategy(name="LogSuccess", symbol="ES")
    strategy.identifier = 803
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    result = await resources.refresh_dom_stream(strategy, reason="manual testing")
    assert result is True

    session = telemetry._sessions[strategy.identifier]
    success_entries = [
        entry
        for entry in session.iter_logs()
        if entry.message == "DOM stream refresh completed"
    ]
    assert success_entries, "expected DOM refresh success log"
    success_details = success_entries[-1].details or {}
    assert success_details["cause_code"] == "dom/refresh_success"
    assert success_details["cause_category"] == "dom_service"
    assert success_details["refresh_reason"] == "manual testing"


@pytest.mark.anyio(backend="asyncio")
async def test_dom_refresh_waits_for_helper_then_succeeds() -> None:
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    resources = StrategyServiceResources()
    resources.runtime_telemetry = telemetry
    resources.market_data_throttles = {"dom": 0.05}

    class _DomService:
        def __init__(self) -> None:
            self._bootstrapper = None
            self.refresh_calls: list[tuple[str, str | None]] = []

        def set_bootstrapper(self, bootstrapper) -> None:  # type: ignore[override]
            self._bootstrapper = bootstrapper

        async def refresh_symbol(self, symbol: str, timeframe: str | None = None) -> bool:
            self.refresh_calls.append((symbol, timeframe))
            return True

    dom_service = _DomService()
    resources.dom_service = dom_service

    helper = RecordingBootstrapper()
    dom_strategy = DOMSubscriptionStrategy(name="LateHelper", symbol="ES")
    dom_strategy.timeframe = "1m"
    dom_strategy.identifier = 900
    dom_strategy.set_dependencies(runtime_telemetry=telemetry)
    dom_strategy._telemetry_start_session()
    resources.manager.register(dom_strategy, auto_start=False)
    resources._strategy_configs["LateHelper"] = StrategyConfigModel(
        strategy_id="LateHelper",
        strategy_type="dom_strategy",
        title="LateHelper",
        primary_symbol="ES",
        strategy_origin="internal",
    )

    initial_result = await resources.refresh_dom_stream(dom_strategy, reason="initial probe")
    assert initial_result is False
    assert dom_service.refresh_calls == []

    resources.set_market_data_dependencies(bootstrapper=helper)
    assert resources.subscription_coordinator is not None
    assert await resources.seed_market_data_subscriptions() is True
    assert helper.ensured, "expected helper to be seeded once wired"

    final_result = await resources.refresh_dom_stream(dom_strategy, reason="post-helper")
    assert final_result is True
    assert dom_service.refresh_calls[-1] == ("ES", "bar_1m")
