from __future__ import annotations

import asyncio
from pathlib import Path
import time

from typing import Any, Dict, Mapping, Sequence

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from src.account import AccountServiceResources, create_app
from src.account.service import AccountDataService, AccountDataUnavailable
from src.app_logging.config import LoggingConfig
from src.ib.client import AccountSummaryItem, PositionItem
from src.common.market_data.bootstrap import SubscriptionEnsureResult, SubscriptionReleaseResult
from src.queue_manager.queue import TaskQueue
from src.queue_manager.settings import QueueSettings

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class DummyRedisClient:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []
        self.hashes: dict[str, dict[str, str]] = {}

    async def ping(self) -> None:  # pragma: no cover - simple awaitable
        return None

    async def publish(self, channel: str, payload: str) -> int:
        self.messages.append((channel, payload))
        return 1

    async def hset(self, name: str, key: str, value: str) -> int:
        bucket = self.hashes.setdefault(name, {})
        bucket[key] = value
        return 1

    async def hdel(self, name: str, key: str) -> int:
        bucket = self.hashes.get(name)
        if bucket is None or key not in bucket:
            return 0
        del bucket[key]
        if not bucket:
            self.hashes.pop(name, None)
        return 1


class DummyRedisManager:
    def __init__(self) -> None:
        self.initialised = False
        self.closed = False
        self.client = DummyRedisClient()

    async def init_pool(self) -> DummyRedisClient:
        self.initialised = True
        await self.client.ping()
        return self.client

    async def get_client(self) -> DummyRedisClient:
        self.initialised = True
        return self.client

    async def close(self) -> None:
        self.closed = True


class UnavailableRedisClient(DummyRedisClient):
    def __init__(self) -> None:
        super().__init__()
        self._attempts: dict[str, int] = {}

    async def publish(self, channel: str, payload: str) -> int:  # pragma: no cover - simple stub
        attempts = self._attempts.get(channel, 0)
        self._attempts[channel] = attempts + 1
        if channel.endswith("account.snapshots"):
            if attempts == 0:
                raise ConnectionError("redis unavailable")
            return 1
        raise ConnectionError("redis unavailable")


class RecordingMarketDataHelper:
    def __init__(self) -> None:
        self.ensure_calls: list[dict[str, Any]] = []
        self.release_calls: list[dict[str, Any]] = []

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source: str,
        streams: Sequence[str] | str | None,
    ) -> SubscriptionEnsureResult:
        stream_values: tuple[str, ...]
        if streams is None:
            stream_values = tuple()
        elif isinstance(streams, str):
            stream_values = (streams,)
        else:
            stream_values = tuple(streams)
        record = {
            "owner_id": owner_id,
            "symbol": symbol,
            "timeframe": timeframe,
            "streams": stream_values,
            "source": source,
        }
        self.ensure_calls.append(record)
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=f"sub-{symbol}",
            attempts=1,
            enabled_streams=frozenset(stream_values),
            symbol_state={"symbol": symbol, "status": "enabled"},
            subscribers=[{"owner_id": owner_id, "source": source}],
            ticker_subscribers=[{"owner_id": owner_id, "source": source}],
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source: str,
        streams: Sequence[str] | str | None = None,
    ) -> SubscriptionReleaseResult:
        stream_values: tuple[str, ...]
        if streams is None:
            stream_values = tuple()
        elif isinstance(streams, str):
            stream_values = (streams,)
        else:
            stream_values = tuple(streams)
        record = {
            "owner_id": owner_id,
            "symbol": symbol,
            "timeframe": timeframe,
            "streams": stream_values,
            "source": source,
        }
        self.release_calls.append(record)
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=f"sub-{symbol}",
            attempts=1,
            enabled_streams=frozenset(),
            symbol_state={"symbol": symbol, "status": "disabled"},
        )


class FailingRedisManager:
    def __init__(self) -> None:
        self.initialised = False
        self.closed = False
        self.calls = 0
        self.client = UnavailableRedisClient()

    async def init_pool(self) -> None:
        self.initialised = True
        return self.client

    async def get_client(self) -> DummyRedisClient:
        self.initialised = True
        self.calls += 1
        return self.client

    async def close(self) -> None:
        self.closed = True


class DummyEngine:
    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class DummyIBClient:
    def __init__(
        self,
        summary_items: list[AccountSummaryItem],
        position_items: list[PositionItem],
        *,
        pnl_snapshots: list[dict[str, float | None] | None] | None = None,
    ) -> None:
        self.summary_items = summary_items
        self.position_items = position_items
        self.summary_calls = 0
        self.positions_calls = 0
        self.pnl_calls = 0
        self._pnl_snapshots = list(pnl_snapshots or [])
        self.disconnected = False

    async def get_account_summary(self) -> list[AccountSummaryItem]:
        self.summary_calls += 1
        return list(self.summary_items)

    async def get_positions(self) -> list[PositionItem]:
        self.positions_calls += 1
        return list(self.position_items)

    async def get_account_pnl(
        self, account: str | None = None
    ) -> dict[str, float | None] | None:
        self.pnl_calls += 1
        if self._pnl_snapshots:
            return self._pnl_snapshots.pop(0)
        return None

    async def disconnect(self) -> None:
        self.disconnected = True

    def queue_pnl_snapshot(self, snapshot: dict[str, float | None] | None) -> None:
        self._pnl_snapshots.append(snapshot)


@pytest.mark.anyio("asyncio")
async def test_create_app_initialises_dependencies(
    tmp_path, monkeypatch, account_settings_factory
) -> None:
    monkeypatch.setenv("ACCOUNT_AUTO_CONFIGURE_IB", "0")
    log_dir = tmp_path / "logs"
    logging_config = LoggingConfig(
        module_name="account-service-test",
        log_dir=log_dir,
        stream=True,
    )

    redis_manager = DummyRedisManager()

    created_engines: list[DummyEngine] = []

    def database_factory() -> DummyEngine:
        engine = DummyEngine()
        created_engines.append(engine)
        return engine

    class RecordingTaskQueue(TaskQueue):
        def __init__(self, settings: QueueSettings) -> None:
            super().__init__(settings)
            self.actions: list[str] = []

        async def enqueue(
            self,
            payload: Mapping[str, Any] | Dict[str, Any],
            *,
            message_id: str | None = None,
        ) -> Any:
            self.actions.append(str(payload.get("action")))
            return await super().enqueue(payload, message_id=message_id)

    queue = RecordingTaskQueue(QueueSettings(name="account-subscription"))

    resources = AccountServiceResources(
        logging_config=logging_config,
        redis_manager=redis_manager,
        database_factory=database_factory,  # type: ignore[assignment]
        queues={queue.name: queue},
    )

    settings = account_settings_factory({"ACCOUNT_CORS_ENABLED": False})
    app = create_app(settings=settings, resources=resources)

    assert app.state.settings is settings
    assert app.state.resources is resources

    with TestClient(app) as client:
        assert redis_manager.initialised is True
        assert created_engines, "database factory should be invoked during startup"

        response = client.get("/healthz")
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "ok"
        dependencies = payload["dependencies"]
        assert dependencies["redis"] is True
        assert dependencies["database"] is True
        queues_status = dependencies["queues"]
        assert queue.name in queues_status
        assert queues_status[queue.name]["size"] == 0

    assert redis_manager.closed is True
    assert created_engines[0].disposed is True


@pytest.mark.anyio("asyncio")
async def test_create_app_auto_configures_ib_factory(
    monkeypatch, account_settings_factory
) -> None:
    monkeypatch.delenv("ACCOUNT_AUTO_CONFIGURE_IB", raising=False)
    monkeypatch.setenv("IB_GATEWAY_HOST", "ib-gateway")
    monkeypatch.setenv("IB_GATEWAY_PORT", "4002")
    monkeypatch.setenv("IB_CLIENT_ID", "42")

    created: list[object] = []

    class DummyAutoClient:
        def __init__(self, settings, **_: object) -> None:
            self.settings = settings
            created.append(settings)

        async def disconnect(self) -> None:  # pragma: no cover - not used in test
            return None

    monkeypatch.setattr("src.account.application.IBAsyncClient", DummyAutoClient)

    resources = AccountServiceResources()
    settings = account_settings_factory(
        {
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_CORS_ENABLED": False,
        }
    )

    app = create_app(settings=settings, resources=resources)

    assert resources.ib_client_factory is not None
    factory = app.state.ib_client_factory
    assert callable(factory)
    client = factory()
    assert isinstance(client, DummyAutoClient)
    assert client.settings.host == "ib-gateway"
    assert client.settings.port == 4002
    assert client.settings.client_id == 42
    assert created, "factory should instantiate DummyAutoClient"


def test_create_app_configures_logging_when_not_provided(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account_settings_factory,
) -> None:
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("LOG_STREAM", "0")

    settings = account_settings_factory({"ACCOUNT_CORS_ENABLED": False})
    app = create_app(settings=settings)

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config
    assert config.module_name == "account_service"
    assert Path(config.log_dir) == tmp_path / "account_service"
    assert config.rotation == "midnight"
    assert config.retention_days == 7
    assert config.stream is False


def _build_summary(account: str, value: str = "100000") -> list[AccountSummaryItem]:
    return [
        AccountSummaryItem(account=account, tag="NetLiquidation", value=value, currency="USD"),
        AccountSummaryItem(account=account, tag="AvailableFunds", value="50000", currency="USD"),
    ]


def _build_positions(account: str) -> list[PositionItem]:
    return [
        PositionItem(
            account=account,
            contract_id=1,
            symbol="ES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=2.0,
            avg_cost=4200.5,
            local_symbol="ESZ4",
            primary_exchange="GLOBEX",
            trading_class="ES",
        ),
        PositionItem(
            account=account,
            contract_id=2,
            symbol="AAPL",
            sec_type="STK",
            exchange="NASDAQ",
            currency="USD",
            position=10.0,
            avg_cost=180.0,
            local_symbol="AAPL",
            primary_exchange="NASDAQ",
            trading_class="NMS",
        ),
    ]


@pytest.mark.anyio("asyncio")
async def test_account_endpoint_uses_cache(tmp_path, account_settings_factory) -> None:
    redis_manager = DummyRedisManager()
    account_id = "DU111111"
    pnl_values = {"RealizedPnL": 1250.5, "UnrealizedPnL": -42.0}
    ib_client = DummyIBClient(
        _build_summary(account_id),
        _build_positions(account_id),
        pnl_snapshots=[pnl_values],
    )

    resources = AccountServiceResources(
        redis_manager=redis_manager,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
    )
    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.get("/account")
        assert response.status_code == 200
        payload = response.json()
        assert payload["account"] == account_id
        assert payload["fields"]["NetLiquidation"]["value"] == "100000"
        assert payload["metrics"]["NetLiquidation"] == pytest.approx(100000.0)
        assert payload["metrics"]["RealizedPnL"] == pytest.approx(pnl_values["RealizedPnL"])
        assert payload["metrics"]["UnrealizedPnL"] == pytest.approx(
            pnl_values["UnrealizedPnL"]
        )
        assert ib_client.summary_calls == 1
        assert ib_client.positions_calls == 1
        assert ib_client.pnl_calls == 1

        cached = client.get("/account")
        assert cached.status_code == 200
        assert ib_client.summary_calls == 1

        summary_response = client.get("/account/summary")
        assert summary_response.status_code == 200
        summary_payload = summary_response.json()
        assert summary_payload["metrics"]["RealizedPnL"] == pytest.approx(
            pnl_values["RealizedPnL"]
        )
        assert summary_payload["metrics"]["UnrealizedPnL"] == pytest.approx(
            pnl_values["UnrealizedPnL"]
        )
        ib_client.summary_items = _build_summary(account_id, value="120000")
        ib_client.queue_pnl_snapshot(None)
        refreshed = client.get("/account", params={"refresh": "true"})
        assert refreshed.status_code == 200
        assert ib_client.summary_calls == 2
        assert refreshed.json()["metrics"]["NetLiquidation"] == pytest.approx(120000.0)
        assert refreshed.json()["metrics"]["RealizedPnL"] == pytest.approx(
            pnl_values["RealizedPnL"]
        )
        assert refreshed.json()["metrics"]["UnrealizedPnL"] == pytest.approx(
            pnl_values["UnrealizedPnL"]
        )
        assert ib_client.pnl_calls == 2


@pytest.mark.anyio("asyncio")
async def test_refresh_bootstraps_market_data_subscriptions(account_settings_factory) -> None:
    settings = account_settings_factory(
        {
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_MARKET_DATA_CHANNEL_PREFIX": "prod.",
        }
    )
    account_id = "DU777777"
    ib_client = DummyIBClient(
        _build_summary(account_id),
        _build_positions(account_id),
    )
    helper = RecordingMarketDataHelper()

    service = AccountDataService(
        settings,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
        redis_manager=None,
    )

    service.configure_market_data_helper(
        helper,
        owner_id="account-service",
        channel_prefix=settings.market_data_channel_prefix,
        ticker_channel=settings.market_data_ticker_channel,
    )

    assert service._ticker_channel_prefix == "prod.market.ticker"
    assert service._ticker_channel_for_symbol("ES") == "prod.market.ticker-ES"

    await service.refresh()

    assert len(helper.ensure_calls) == 2
    ensured_symbols = {call["symbol"] for call in helper.ensure_calls}
    assert ensured_symbols == {"ES", "AAPL"}
    assert all(call["streams"] == ("ticker",) for call in helper.ensure_calls)
    assert all(call["source"] == "account-service" for call in helper.ensure_calls)

    subscription_snapshot = service.get_market_data_subscriptions()
    assert subscription_snapshot["count"] == 2
    payload_map = {item["symbol"]: item for item in subscription_snapshot["items"]}
    assert payload_map["ES"]["symbol_state"]["symbol"] == "ES"
    assert payload_map["ES"]["symbol_state"]["status"] == "enabled"
    assert payload_map["ES"]["ticker_subscribers"][0]["owner_id"] == "account-service"
    assert payload_map["AAPL"]["symbol_state"]["symbol"] == "AAPL"
    assert payload_map["AAPL"]["ticker_subscribers"][0]["source"] == "account-service"

    await service.refresh()
    assert len(helper.ensure_calls) == 2  # no duplicate ensures

    ib_client.position_items = []
    await service.refresh()
    released_symbols = {call["symbol"] for call in helper.release_calls}
    assert released_symbols == {"ES", "AAPL"}
    assert all(call["streams"] == ("ticker",) for call in helper.release_calls)
    assert all(call["source"] == "account-service" for call in helper.release_calls)

    subscription_snapshot = service.get_market_data_subscriptions()
    assert subscription_snapshot["count"] == 0

    await service.shutdown()


@pytest.mark.anyio("asyncio")
async def test_positions_endpoint_returns_positions(account_settings_factory) -> None:
    redis_manager = DummyRedisManager()
    account_id = "DU222222"
    ib_client = DummyIBClient(_build_summary(account_id), _build_positions(account_id))

    resources = AccountServiceResources(
        redis_manager=redis_manager,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
    )
    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.get("/positions")
        assert response.status_code == 200
        data = response.json()
        assert data["account"] == account_id
        assert data["count"] == 2
        assert len(data["positions"]) == 2
        for position in data["positions"]:
            symbol = position.get("symbol")
            sec_type = position.get("sec_type")
            expected_scale = 1.0
            if isinstance(symbol, str):
                expected_scale = settings.price_normalization_rules.get(
                    symbol, expected_scale
                )
            if isinstance(symbol, str) and isinstance(sec_type, str):
                sec_rule_key = f"{sec_type}:{symbol}"
                expected_scale = settings.price_normalization_rules.get(
                    sec_rule_key, expected_scale
                )
            assert position["price_scale"] == pytest.approx(expected_scale)
            if expected_scale != 1.0:
                assert position["price_scale_source"].startswith("rule.")
            else:
                assert position["price_scale_source"] == "default"
        assert ib_client.summary_calls == 1
        assert ib_client.positions_calls == 1


@pytest.mark.anyio("asyncio")
async def test_account_subscription_publishes_to_redis(account_settings_factory) -> None:
    redis_manager = DummyRedisManager()
    account_id = "DU333333"
    ib_client = DummyIBClient(_build_summary(account_id), _build_positions(account_id))
    settings = account_settings_factory(
        {
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_SUBSCRIPTION_POLL_INTERVAL": 0.05,
            "ACCOUNT_REDIS_CHANNEL_PREFIX": "test:",
        }
    )
    class RecordingTaskQueue(TaskQueue):
        def __init__(self, settings: QueueSettings) -> None:
            super().__init__(settings)
            self.actions: list[str] = []

        async def enqueue(
            self,
            payload: Mapping[str, Any] | Dict[str, Any],
            *,
            message_id: str | None = None,
        ) -> Any:
            self.actions.append(str(payload.get("action")))
            return await super().enqueue(payload, message_id=message_id)

    queue = RecordingTaskQueue(QueueSettings(name="account-subscription"))
    service = AccountDataService(
        settings,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
        redis_manager=redis_manager,
        command_queue=queue,
    )

    await service.startup()
    subscribe = await service.subscribe()
    assert subscribe["status"] == "subscribed"
    assert service.is_publishing is True
    await asyncio.sleep(0.12)
    await service.unsubscribe()
    assert service.is_publishing is False
    await service.shutdown()

    assert ib_client.summary_calls >= 1
    assert ib_client.disconnected is True
    assert queue.inflight() == 0

    channels = [channel for channel, _ in redis_manager.client.messages]
    assert (
        f"{settings.redis_channel_prefix}{settings.redis_account_channel}" in channels
    )
    assert (
        f"{settings.redis_channel_prefix}{settings.redis_positions_channel}" in channels
    )


@pytest.mark.anyio("asyncio")
async def test_subscribe_endpoint_handles_missing_ib_factory(
    monkeypatch, account_settings_factory
) -> None:
    monkeypatch.setenv("ACCOUNT_AUTO_CONFIGURE_IB", "0")
    resources = AccountServiceResources()
    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
        }
    )
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.post("/account/subscribe")
        assert response.status_code == 503


@pytest.mark.anyio("asyncio")
async def test_account_service_requires_ib_client(account_settings_factory) -> None:
    settings = account_settings_factory({"ACCOUNT_PUBLISH_ON_STARTUP": False})
    service = AccountDataService(settings, ib_client_factory=None, redis_manager=None)

    with pytest.raises(AccountDataUnavailable):
        await service.get_account_snapshot()


@pytest.mark.anyio("asyncio")
async def test_subscribe_and_unsubscribe_endpoints_drive_scheduler(
    account_settings_factory,
) -> None:
    redis_manager = DummyRedisManager()
    account_id = "DU444444"
    ib_client = DummyIBClient(_build_summary(account_id), _build_positions(account_id))

    class RecordingTaskQueue(TaskQueue):
        def __init__(self, settings: QueueSettings) -> None:
            super().__init__(settings)
            self.actions: list[str] = []

        async def enqueue(
            self,
            payload: Mapping[str, Any] | Dict[str, Any],
            *,
            message_id: str | None = None,
        ) -> Any:
            self.actions.append(str(payload.get("action")))
            return await super().enqueue(payload, message_id=message_id)

    queue = RecordingTaskQueue(QueueSettings(name="account-subscription"))
    resources = AccountServiceResources(
        redis_manager=redis_manager,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
        queues={queue.name: queue},
    )
    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_SUBSCRIPTION_QUEUE": queue.name,
            "ACCOUNT_SUBSCRIPTION_POLL_INTERVAL": 0.05,
            "ACCOUNT_REDIS_CHANNEL_PREFIX": "test:",
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.post("/account/subscribe")
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "subscribed"
        assert payload["subscriptions"] == 1

        await asyncio.sleep(0.12)

        unsubscribe = client.post("/account/unsubscribe")
        assert unsubscribe.status_code == 200
        unsub_payload = unsubscribe.json()
        assert unsub_payload["status"] == "unsubscribed"
        assert unsub_payload["subscriptions"] == 0

    actions = queue.actions
    assert "publish" in actions, "scheduler should enqueue publish tasks"
    assert "subscribe" in actions
    assert "unsubscribe" in actions


@pytest.mark.anyio("asyncio")
async def test_subscribe_endpoint_degrades_when_redis_publish_fails(
    account_settings_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id = "DU999999"
    redis_manager = FailingRedisManager()
    ib_client = DummyIBClient(_build_summary(account_id), _build_positions(account_id))

    monkeypatch.setattr(
        "src.redis_client.pubsub.redis_exceptions",
        type(
            "_RedisExceptions",
            (),
            {
                "ConnectionError": ConnectionError,
                "RedisError": ConnectionError,
                "TimeoutError": asyncio.TimeoutError,
            },
        ),
        raising=False,
    )

    resources = AccountServiceResources(
        redis_manager=redis_manager,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
    )
    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_REDIS_CHANNEL_PREFIX": "test:",
            "ACCOUNT_SERVICE_REGISTRY_ENABLED": False,
            "ACCOUNT_SERVICE_DISCOVERY_ENABLED": False,
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        service: AccountDataService = client.app.state.account_service
        baseline_calls = redis_manager.calls
        start = time.perf_counter()
        response = client.post("/account/subscribe")
        duration = time.perf_counter() - start

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "degraded"
        assert payload["subscriptions"] == 1
        assert duration < 0.5

        assert redis_manager.calls == baseline_calls + 4
        assert service._pubsub is None

        await service.publish_once()
        assert redis_manager.calls == baseline_calls + 4

        unsubscribe = client.post("/account/unsubscribe")
        assert unsubscribe.status_code == 200

    assert redis_manager.client.messages == []


@pytest.mark.anyio("asyncio")
async def test_subscribe_endpoint_degrades_when_snapshot_times_out(
    account_settings_factory,
) -> None:
    account_id = "DU000001"

    class SlowIBClient(DummyIBClient):
        async def get_account_summary(self) -> list[AccountSummaryItem]:
            await asyncio.sleep(0.2)
            return await super().get_account_summary()

        async def get_positions(self) -> list[PositionItem]:
            await asyncio.sleep(0.2)
            return await super().get_positions()

    slow_client = SlowIBClient(
        _build_summary(account_id),
        _build_positions(account_id),
    )

    resources = AccountServiceResources(
        redis_manager=DummyRedisManager(),
        ib_client_factory=lambda: slow_client,  # type: ignore[arg-type]
    )
    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_SNAPSHOT_TIMEOUT": 0.05,
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        start = time.perf_counter()
        response = client.post("/account/subscribe")
        duration = time.perf_counter() - start

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "degraded"
        assert payload["subscriptions"] == 1
        assert duration < 0.2
        warning_header = response.headers.get("X-Account-Refresh-Warning")
        assert warning_header is not None
        assert "Timed out" in warning_header

        unsubscribe = client.post("/account/unsubscribe")
        assert unsubscribe.status_code == 200

@pytest.mark.anyio("asyncio")
async def test_positions_endpoint_applies_normalization_rules(
    account_settings_factory,
) -> None:
    redis_manager = DummyRedisManager()
    account_id = "DU555555"
    ib_client = DummyIBClient(
        _build_summary(account_id),
        [
            PositionItem(
                account=account_id,
                contract_id=10,
                symbol="MNQ",
                sec_type="FUT",
                exchange="CME",
                currency="USD",
                position=1.0,
                avg_cost=15800.0,
            ),
            PositionItem(
                account=account_id,
                contract_id=11,
                symbol="AAPL",
                sec_type="STK",
                exchange="NASDAQ",
                currency="USD",
                position=5.0,
                avg_cost=190.0,
            ),
        ],
    )

    resources = AccountServiceResources(
        redis_manager=redis_manager,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
    )

    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_PRICE_NORMALIZATION_RULES": {"FUT:MNQ": 0.5},
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.get("/positions")
        assert response.status_code == 200
        payload = response.json()
        assert payload["count"] == 2
        mnq = next(pos for pos in payload["positions"] if pos["symbol"] == "MNQ")
        assert mnq["avg_cost"] == pytest.approx(7900.0)
        assert mnq["price_scale"] == pytest.approx(0.5)
        assert mnq["price_scale_source"] == "rule.FUT:MNQ"
        aapl = next(pos for pos in payload["positions"] if pos["symbol"] == "AAPL")
        assert aapl["avg_cost"] == pytest.approx(190.0)
        assert aapl["price_scale"] == pytest.approx(1.0)
        assert aapl["price_scale_source"] == "default"


@pytest.mark.anyio("asyncio")
async def test_positions_endpoint_uses_default_normalization_rules(
    account_settings_factory,
) -> None:
    redis_manager = DummyRedisManager()
    account_id = "DU777777"
    ib_client = DummyIBClient(
        _build_summary(account_id),
        [
            PositionItem(
                account=account_id,
                contract_id=42,
                symbol="MNQ",
                sec_type="FUT",
                exchange="CME",
                currency="USD",
                position=1.0,
                avg_cost=15800.0,
            )
        ],
    )

    resources = AccountServiceResources(
        redis_manager=redis_manager,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
    )

    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.get("/positions")
        assert response.status_code == 200
        payload = response.json()
        assert payload["count"] == 1
        mnq = payload["positions"][0]
        assert mnq["avg_cost"] == pytest.approx(7900.0)
        assert mnq["price_scale"] == pytest.approx(0.5)
        assert mnq["price_scale_source"].startswith("rule.")


@pytest.mark.anyio("asyncio")
async def test_positions_endpoint_normalizes_mym_with_default_rules(
    account_settings_factory,
) -> None:
    redis_manager = DummyRedisManager()
    account_id = "DU888888"
    ib_client = DummyIBClient(
        _build_summary(account_id),
        [
            PositionItem(
                account=account_id,
                contract_id=77,
                symbol="MYM",
                sec_type="FUT",
                exchange="CME",
                currency="USD",
                position=1.0,
                avg_cost=38000.0,
            )
        ],
    )

    resources = AccountServiceResources(
        redis_manager=redis_manager,
        ib_client_factory=lambda: ib_client,  # type: ignore[arg-type]
    )

    settings = account_settings_factory(
        {
            "ACCOUNT_CORS_ENABLED": False,
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
        }
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.get("/positions")
        assert response.status_code == 200
        payload = response.json()
        assert payload["count"] == 1
        mym = payload["positions"][0]
        assert mym["symbol"] == "MYM"
        assert mym["avg_cost"] == pytest.approx(76000.0)
        assert mym["price_scale"] == pytest.approx(2.0)
        assert mym["price_scale_source"].startswith("rule.")
