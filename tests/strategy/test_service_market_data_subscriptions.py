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
from src.strategy.resources import StrategyServiceResources


class DummyStrategy(BaseStrategy):
    symbol: str = "ES"
    interval: str = "1m"


class RecordingBootstrapper:
    def __init__(self) -> None:
        self.ensured: list[tuple[str, str, str | None, dict[str, float | None], dict[str, str]]] = []
        self.released: list[tuple[str, str, str | None]] = []
        self._ids: dict[tuple[str, str | None], str] = {}

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,  # type: ignore[override]
        metadata=None,
    ) -> SubscriptionEnsureResult:
        payload = (
            owner_id,
            symbol,
            timeframe,
            dict(throttles),
            dict(metadata or {}),
        )
        self.ensured.append(payload)
        subscription_id = f"{symbol}:{timeframe or 'none'}"
        self._ids[(symbol, timeframe)] = subscription_id
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
        )

    async def release_subscription(
        self, owner_id: str, symbol: str, timeframe: str | None
    ) -> SubscriptionReleaseResult:
        self.released.append((owner_id, symbol, timeframe))
        subscription_id = self._ids.get((symbol, timeframe)) or f"{symbol}:{timeframe or 'none'}"
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=subscription_id,
            attempts=1,
        )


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
    assert len(helper.ensured) == 1
    owner_id, symbol, timeframe, throttles, metadata = helper.ensured[0]
    assert owner_id == "strategy-service"
    assert symbol == "ES"
    assert timeframe == "bar_1m"
    assert metadata["strategy_origin"] == "external"

    await runner._dispatch_started(alpha)
    await runner._dispatch_started(beta)
    assert len(helper.ensured) == 1

    await runner._dispatch_stopped(alpha)
    assert helper.released == []

    await runner._dispatch_stopped(beta)
    assert helper.released == [("strategy-service", "ES", "bar_1m")]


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
    owner_id, symbol, timeframe, _, _ = helper.ensured[-1]
    assert owner_id == "strategy-service"
    assert symbol == "ES"
    assert timeframe == "bar_1m"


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
        "ES",
        "1s",
        metadata=metadata,
    )
    assert ensured is True
    assert helper.ensured, "expected futures subscription to be requested"

    _, symbol, timeframe, _, payload = helper.ensured[-1]
    assert symbol == "ES"
    assert timeframe == "bar_1s"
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
                    dict[str, str],
                ]
            ] = []

        async def ensure_subscription(
            self,
            owner_id: str,
            symbol: str,
            timeframe: str | None,
            throttles,
            metadata=None,
        ) -> SubscriptionEnsureResult:
            self.ensure_calls.append(
                (
                    owner_id,
                    symbol,
                    timeframe,
                    dict(throttles),
                    dict(metadata or {}),
                )
            )
            return SubscriptionEnsureResult(
                success=True,
                subscription_id="auto",
                attempts=1,
            )

        async def release_subscription(
            self, owner_id: str, symbol: str, timeframe: str | None
        ) -> SubscriptionReleaseResult:
            return SubscriptionReleaseResult(
                success=True,
                subscription_id="auto",
                attempts=1,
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

    ensured = await coordinator.ensure("alpha", "ES", "1m")
    assert ensured is True

    assert bootstrapper.ensure_calls, "expected ensure_subscription to be invoked"
    owner_id, symbol, timeframe, throttles, metadata = bootstrapper.ensure_calls[0]
    assert owner_id == "strategy-service"
    assert symbol == "ES"
    assert timeframe == "bar_1m"
    assert "dom" in throttles and "bar" in throttles
    assert metadata.get("source") == "strategy-service"
