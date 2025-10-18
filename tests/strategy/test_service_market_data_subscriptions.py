import pytest

from src.common.market_data.bootstrap import (
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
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
async def test_strategy_resources_coordinate_market_data(strategy_settings_factory) -> None:
    helper = RecordingBootstrapper()
    settings = strategy_settings_factory({})
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.market_data_throttles = {"dom": 0.1, "ticker": 0.2}
    resources.set_market_data_dependencies(bootstrapper=helper)

    runner = resources.create_runner()
    resources.attach_market_data_handlers(runner)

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
