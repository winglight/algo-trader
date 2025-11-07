import asyncio
import copy
import threading
from datetime import datetime, timezone
from types import MethodType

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
from src.strategies.candle import CandleSubscriptionStrategy
from src.strategies.dom import DOMSubscriptionStrategy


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
        streams=None,
        throttles=None,
        channels=None,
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
    assert any(
        entry[-2].get("strategy_origin") == "external" for entry in helper.ensured
    ), "expected at least one external strategy ensure"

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
    assert ensured is True
    assert helper.ensured, "expected futures subscription to be requested"

    _, symbol, timeframe, _, streams, payload, channels = helper.ensured[-1]
    assert symbol == "ES"
    assert timeframe == "bar_1s"
    assert streams == frozenset({"bar"})
    assert channels == {}
    assert payload.get("sec_type") == "FUT"
    assert payload.get("exchange") == "CME"
    assert payload.get("tradingClass") == "ES"
    assert payload.get("localSymbol", "").startswith("ES")
    assert payload.get("multiplier") == "50"

    expiry = payload.get("lastTradeDateOrContractMonth")
    assert isinstance(expiry, str) and expiry.isdigit() and len(expiry) in {6, 8}

    contract_month = payload.get("contractMonth")
    assert isinstance(contract_month, str) and contract_month.isdigit()

    env = load_market_data_example_defaults()
    md_settings = load_market_data_settings(env)
    service = MarketDataService(md_settings)
    subscription = MarketDataSubscription(
        symbol=symbol,
        sec_type="FUT",
        exchange=payload.get("exchange"),
        enable_dom=False,
        enable_bars=False,
        metadata=payload,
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
    assert ensured is True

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
    assert metadata.get("source") == "strategy-service"
    assert channels == {}


@pytest.mark.anyio(backend="asyncio")
async def test_market_data_snapshot_publish_from_thread() -> None:
    channel = RecordingChannel()
    bootstrapper = RecordingBootstrapper()
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="strategy-service",
        throttles={},
    )

    base_snapshot = {
        "subscriptions": [
            {
                "subscription_id": "alpha-sub",
                "symbol": "ES",
                "timeframe": "bar_1m",
                "streams": ["ticker"],
                "channels": {"ticker": "feed"},
                "metadata": {"source": "test"},
                "owner_id": "strategy-service",
                "started_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
                "strategy_ids": ["alpha"],
                "ref_count": 1,
            }
        ],
        "strategies": {
            "alpha": {
                "symbol": "ES",
                "timeframe": "bar_1m",
                "streams": ["ticker"],
                "channels": {"ticker": "feed"},
                "active": True,
            }
        },
        "health": {},
        "metrics": {"foo": 1},
        "last_failure_at": None,
        "last_retry_at": None,
    }

    async def fake_snapshot_state(self: StrategyMarketDataCoordinator) -> dict[str, object]:
        return copy.deepcopy(base_snapshot)

    coordinator.snapshot_state = MethodType(fake_snapshot_state, coordinator)

    resources = StrategyServiceResources()
    resources.subscription_coordinator = coordinator
    resources.pubsub_channel = channel

    resources._attach_market_data_snapshot_handlers()

    # Allow any scheduled bootstrap publish to complete before assertions.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    channel.messages.clear()

    await resources._publish_market_data_snapshot()
    channel.messages.clear()

    def trigger() -> None:
        coordinator._notify_state_change_from_sync()

    thread = threading.Thread(target=trigger)
    thread.start()
    thread.join()

    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert channel.messages, "expected snapshot publish from background thread"
    topic, payload = channel.messages[-1]
    assert topic == "strategy.market_data"
    assert isinstance(payload, dict)
    assert payload["subscriptions"] == [
        {
            "subscription_id": "alpha-sub",
            "symbol": "ES",
            "timeframe": "bar_1m",
            "streams": ["ticker"],
            "channels": {"ticker": "feed"},
            "metadata": {"source": "test"},
            "owner_id": "strategy-service",
            "started_at": base_snapshot["subscriptions"][0]["started_at"].isoformat(),
            "strategy_ids": ["alpha"],
            "ref_count": 1,
        }
    ]
    assert all(isinstance(row, dict) for row in payload["subscriptions"])
    assert payload.get("metrics") == {"foo": 1}
    assert payload.get("strategies", {}).get("alpha", {}).get("streams") == ["ticker"]

    latest_snapshot = resources.get_latest_market_data_snapshot()
    assert latest_snapshot == payload
