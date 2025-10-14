import asyncio

from fastapi.testclient import TestClient

from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings
from src.strategy_service.application import create_app
from src.strategy_service.config import StrategyServiceSettings
from src.strategy.resources import StrategyServiceResources


def test_create_app_auto_configures_risk_repository(monkeypatch) -> None:
    monkeypatch.setenv("MARIADB_URL", "sqlite:///:memory:")
    monkeypatch.delenv("STRATEGY_AUTO_CONFIGURE_DATABASE", raising=False)

    settings = StrategyServiceSettings()
    app = create_app(settings=settings)

    with TestClient(app) as client:
        assert client.app.state.strategy_risk_repository is not None
        assert (
            client.app.state.strategy_risk_repository
            is client.app.state.strategy_resources.risk_repository
        )
        assert client.app.state.logger is not None
        assert client.app.state.strategy_resources.logging_config is not None


class _StubPubSub:
    def __init__(self) -> None:
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscribed.append(channel)
        await asyncio.sleep(0)

    async def unsubscribe(self, channel: str) -> None:
        self.unsubscribed.append(channel)
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    async def listen(self):
        if False:  # pragma: no cover - generator stub
            yield {}
        await asyncio.sleep(0)


class _StubRedis:
    def __init__(self) -> None:
        self.pubsub_instance = _StubPubSub()
        self.published: list[tuple[str, str]] = []

    async def ping(self) -> bool:
        await asyncio.sleep(0)
        return True

    def pubsub(self) -> _StubPubSub:
        return self.pubsub_instance

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        await asyncio.sleep(0)
        return 1

    async def close(self) -> None:
        await asyncio.sleep(0)


def test_create_app_injects_pubsub_dependency(monkeypatch) -> None:
    monkeypatch.delenv("MARIADB_URL", raising=False)
    monkeypatch.setenv("STRATEGY_AUTO_CONFIGURE_DATABASE", "false")

    stub_redis = _StubRedis()
    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: stub_redis
    )
    resources = StrategyServiceResources(redis_manager=manager)
    settings = StrategyServiceSettings()
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        deps = client.app.state.strategy_resources.shared_dependencies
        assert "pubsub" in deps
        assert deps["pubsub"] is resources.pubsub_channel
        manager_state = client.app.state.strategy_manager
        assert manager_state._dependencies["pubsub"] is deps["pubsub"]
        assert deps["dom_channel"] == settings.market_data_dom_channel
        assert deps["ticker_channel"] == settings.market_data_ticker_channel
        assert deps["bar_channel"] == settings.market_data_bar_channel
